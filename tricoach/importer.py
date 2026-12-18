"""De import-pipeline: zip -> parsen -> archief -> SQLite -> trainingslog.md.

Dit is de ene plek waar een upload doorheen gaat, zowel vanuit het dashboard
als vanuit de commandline. Deduplicatie gebeurt hier: een activiteit die al
in de database staat wordt overgeslagen (en komt dus ook niet nogmaals in
het trainingslog). Een duplicaat is niet helemaal voor niets: ontbrekende
summary-velden (zoals de loopdynamiek van sessies die vóór die uitbreiding
zijn geïmporteerd) worden dan alsnog aangevuld uit het FIT-bestand.

Elk aangeleverd FIT-bestand — óók van duplicaten — gaat eerst het
origineel-archief in (zie :mod:`tricoach.archive`), zodat er altijd een
onaangetast origineel bewaard blijft voor verificatie en terugrol.
"""

import sqlite3
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from tricoach.archive import archive_and_register
from tricoach.fit_parser import ParsedActivity, parse_zip
from tricoach.storage import (
    activity_exists,
    enrich_activity_summary,
    enrich_power_records,
    is_deleted,
    save_activity,
    set_excluded_reason,
)
from tricoach.trainingslog import append_entry
from tricoach.transport import suggest_transport
from tricoach.sportzones import TRANSITION, ftp as athlete_ftp, hr_zone_bounds
from tricoach.weather import WindData
from tricoach.zones import time_in_zones

# Een functie die op basis van een sessie een observatie-tekst maakt
# (via Claude, taak session_summary). Mag None zijn.
ObservationFn = Callable[[ParsedActivity, dict[str, int]], str | None]

# Een functie die voor een sessie de winddata ophaalt (Open-Meteo). Mag None
# zijn (dan wordt geen wind opgehaald) en mag zelf None teruggeven (geen GPS,
# zwemmen, geen internet) — dat mag de import nooit laten mislukken.
WeatherFn = Callable[[ParsedActivity], "WindData | None"]


@dataclass
class ImportResult:
    """Uitkomst van één activiteit in een import.

    ``tiz`` en ``observation`` zijn het voorwerk (tijd-in-zones en de korte
    observatie) en worden meegegeven zodat de feedback-stap erop kan voortbouwen
    zonder het nog eens op te vragen. ``user_note`` (de opmerking bij de
    upload), ``training_label`` (het sessielabel van de atleet, bijv.
    "techniek/cadans") en ``wind`` (Open-Meteo) reizen mee zodat de
    feedback-stap ze als context kan meewegen. Bij een duplicaat blijven ze
    leeg; ``enriched`` is dan True als de herimport ontbrekende summary-velden
    heeft aangevuld.

    ``transport_suggested`` betekent: dit lijkt een transport-ritje (korte,
    rustige fietsrit) — de UI hoort dan een bevestigingsvraag te tonen en de
    coach-feedback uit te stellen tot de gebruiker heeft gekozen.
    ``archived`` is het relatieve pad van het gearchiveerde origineel (None
    als archiveren uitstond of de bytes ontbraken).

    ``parse_warning`` draagt een waarschuwing van :func:`tricoach.fit_parser.
    parse_fit` mee als er in hetzelfde bestand een sessie is overgeslagen
    (geen sportveld, of geen bruikbare afstand/duur/hartslag) — zodat zo'n
    sessie nooit stilzwijgend verdwijnt.
    """

    activity: ParsedActivity
    status: str  # "nieuw", "duplicaat", "verwijderd" (blijft verwijderd) of
    #              "overgeslagen" (accept_fn; reden staat in ``observation``)
    tiz: dict[str, int] = field(default_factory=dict)
    observation: str | None = None
    user_note: str | None = None
    training_label: str | None = None
    wind: "WindData | None" = None
    enriched: bool = False
    transport_suggested: bool = False
    archived: str | None = None
    parse_warning: str | None = None


def import_zip(
    zip_path: Path | str,
    conn: sqlite3.Connection,
    config: dict,
    memory_dir: Path,
    observation_fn: ObservationFn | None = None,
    weather_fn: WeatherFn | None = None,
    user_note: str | None = None,
    training_label: str | None = None,
    uploads_dir: Path | None = None,
    accept_fn: "Callable[[ParsedActivity], str | None] | None" = None,
) -> list[ImportResult]:
    """Importeer alle FIT-activiteiten uit één zip. Geeft per activiteit de status terug.

    ``user_note`` en ``training_label`` worden bij elke nieuwe sessie uit deze
    zip opgeslagen en in het trainingslog vermeld. ``weather_fn`` haalt de
    winddata op (Open-Meteo); alles is optioneel. Duplicaten worden vóór elke
    LLM-/API-aanroep afgevangen, zodat een tweede upload geen onnodige calls
    kost — wel worden bij een duplicaat ontbrekende summary-velden aangevuld
    (zo krijgt een herupload van oude zips de loopdynamiek alsnog binnen).

    ``uploads_dir`` is de archiefmap voor de originele FIT-bestanden; met
    None (bijv. in tests) wordt er niet gearchiveerd. Archiveren gebeurt ook
    voor duplicaten en verwijderde sessies: elk aangeleverd origineel blijft
    bewaard, byte-identieke heruploads leveren geen nieuwe versie op.

    ``accept_fn`` (alleen de Garmin-sync gebruikt dit) mag per nieuwe sessie
    een reden teruggeven om haar níet op te slaan — bijv. dezelfde rit, al
    opgenomen door een toestel dat voorgaat. Zo'n sessie krijgt status
    ``"overgeslagen"`` en kost geen LLM- of weer-call. None = gewoon importeren;
    zonder ``accept_fn`` verandert er niets aan de handmatige upload.
    """
    athlete = config["athlete"]
    ftp = athlete_ftp(athlete)
    note = (user_note or "").strip() or None
    label = (training_label or "").strip() or None
    results = []

    # Sessies die parse_fit() niet kon gebruiken (geen sportveld, of geen
    # bruikbare afstand/duur/hartslag) komen hier als tekst binnen — nooit
    # stilzwijgend, ze gaan op het eerste importresultaat van deze zip mee.
    with warnings.catch_warnings(record=True) as gevangen:
        warnings.simplefilter("always")
        acts = parse_zip(zip_path)
    parse_warning = ("; ".join(str(w.message) for w in gevangen)
                     if gevangen else None)

    for act in acts:
        # Wisselsessies (T1/T2 uit een multisport-bestand) zijn geen training:
        # geen LLM-observatie of winddata voor een paar minuten rennen naar de
        # fiets. Wél gewoon opgeslagen en zichtbaar, zie set_excluded_reason
        # hieronder.
        is_wissel = act.sport == TRANSITION

        # Eerst dedup-check: duplicaten kosten geen weer- of API-call.
        # Een soft-verwijderde sessie telt óók als bekend en blijft verwijderd:
        # de status "verwijderd" laat de UI uitleggen hoe je hem kunt herstellen.
        if activity_exists(conn, act.activity_key):
            status = "verwijderd" if is_deleted(conn, act.activity_key) else "duplicaat"
            enriched = enrich_activity_summary(conn, act)
            # Herupload van een rit die vóór de power-uitbreiding is
            # geïmporteerd: vul de vermogensdata (records + afgeleide
            # kolommen) alsnog aan.
            enriched = enrich_power_records(conn, act, ftp) or enriched
            archived = _archive(conn, uploads_dir, act)
            results.append(ImportResult(act, status, enriched=enriched,
                                        archived=archived,
                                        parse_warning=parse_warning))
            parse_warning = None
            continue

        skip_reason = accept_fn(act) if accept_fn else None
        if skip_reason:
            results.append(ImportResult(act, "overgeslagen",
                                        observation=skip_reason,
                                        parse_warning=parse_warning))
            parse_warning = None
            continue

        # De zonegrenzen zijn sport-afhankelijk: hardlopen op de loop-LTHR,
        # fietsen op de fiets-LTHR, zwemmen en wisselsessies zonder zones (None).
        bounds = hr_zone_bounds(athlete, act.sport)
        tiz = time_in_zones(act.records, bounds) if not act.records.empty else {}
        observation = observation_fn(act, tiz) if observation_fn and not is_wissel else None
        wind = weather_fn(act) if weather_fn and not is_wissel else None

        save_activity(conn, act, bounds, user_note=note, wind=wind,
                      training_label=label, ftp=ftp)
        if is_wissel:
            # Automatisch, niet ter bevestiging: een wisselsessie is
            # ondubbelzinnig geen training, in tegenstelling tot een
            # vermoed transport-ritje (zie tricoach.transport).
            set_excluded_reason(conn, act.activity_key, "wissel")
        archived = _archive(conn, uploads_dir, act)
        append_entry(memory_dir, act, tiz, observation, user_note=note,
                     wind=wind, training_label=label)
        results.append(ImportResult(
            act, "nieuw", tiz=tiz, observation=observation, user_note=note,
            training_label=label, wind=wind,
            transport_suggested=suggest_transport(act, config),
            archived=archived, parse_warning=parse_warning,
        ))
        parse_warning = None

    return results


def _archive(conn: sqlite3.Connection, uploads_dir: Path | None,
             act: ParsedActivity) -> str | None:
    """Archiveer het origineel van één activiteit; None als dat niet kan.

    Archiveren mag een import nooit laten mislukken: bij een schrijffout
    blijft de sessie gewoon geïmporteerd, alleen zonder geregistreerd
    origineel (en dus zichtbaar in de verificatierun).
    """
    if uploads_dir is None or act.raw_data is None:
        return None
    try:
        return archive_and_register(conn, uploads_dir, act, act.raw_data).rel_path
    except OSError:
        return None
