"""Parsen van Garmin FIT-bestanden (los of in een zip) naar bruikbare data.

Een FIT-bestand bevat verschillende soorten berichten; wij gebruiken er drie:

- ``session``: één samenvattingsbericht per activiteit (afstand, duur,
  gemiddelde hartslag, enz.). Dit wordt onze sessie-samenvatting.
- ``record``: de seconde-voor-seconde metingen (hartslag, snelheid, cadans).
  Hieruit berekenen we o.a. tijd-in-zones en grafieken.
- ``length``: alleen bij banenzwemmen — één bericht per baan, met slagtype,
  aantal slagen en tijd. Hieruit volgt SWOLF per baan.

**Eén bestand kan meerdere ``session``-berichten bevatten.** Een multisport-
opname (triatlon, brick) in één ``.fit``-bestand bestaat uit een aparte
sessie per onderdeel, inclusief de transities (T1/T2) ertussen — bijv.
zwemmen → transition → fietsen → transition → hardlopen. :func:`parse_fit`
geeft daarom een *lijst* activiteiten terug, één per sessie, niet één per
bestand. Elke sessie krijgt zijn eigen tijdvenster: de record- en
lengte-berichten van het hele bestand worden per sessie bijgesneden op haar
eigen start en duur, zodat bijv. fietsdata nooit in de loopsessie lekt (of
zwemdata verdwijnt doordat een latere sessie de samenvatting overschrijft —
dat was de oorspronkelijke bug, zie ``memory/beslissingen.md``).

De unieke sleutel van een activiteit is normaal de starttijd uit het
``file_id``-bericht (``time_created``): die is per Garmin-activiteit
gegarandeerd uniek en zit altijd in het bestand zelf, dus deduplicatie blijft
werken ongeacht hoe het bestand heet. Bij een bestand met meerdere sessies
delen ze allemaal dezelfde ``time_created`` (het opnamemoment van de hele
multisport-activiteit), dus daar geldt de eigen ``start_time`` van de sessie
als sleutel — die is binnen één bestand altijd uniek.
"""

import io
import warnings
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import fitdecode
import pandas as pd

# Kolommen die we uit record-berichten halen (FIT-veldnaam -> onze kolomnaam).
RECORD_FIELDS = {
    "timestamp": "timestamp",
    "heart_rate": "heart_rate",
    "enhanced_speed": "speed_ms",
    "speed": "speed_ms",  # fallback als enhanced_speed ontbreekt
    "distance": "distance_m",
    "cadence": "cadence",
    "power": "power",
    "enhanced_altitude": "altitude_m",
    "altitude": "altitude_m",
    "position_lat": "lat",
    "position_long": "lon",
}

# Velden uit device_info-berichten: hieruit leiden we de vermogensbron af
# (vermogensmeter buiten vs trainer binnen; zie tricoach.power).
DEVICE_FIELDS = ["manufacturer", "product_name", "device_type",
                 "antplus_device_type", "garmin_product"]

# FIT slaat GPS-posities op als "semicircles" (gehele getallen), niet als graden.
# Omrekenen: graden = semicircles × 180 / 2³¹. Sessies zonder GPS (zwemmen in
# een bad, loop zonder horloge-fix) hebben deze velden simpelweg niet.
SEMICIRCLE_TO_DEGREES = 180.0 / 2**31

# Velden per baan bij zwemmen.
# start_time is essentieel naast timestamp: alle banen van een sessie delen
# (in de praktijk) dezelfde timestamp, alleen start_time maakt rustpauzes
# tussen banen zichtbaar (nodig voor o.a. de CSS-schatting).
LENGTH_FIELDS = ["timestamp", "start_time", "total_timer_time", "total_strokes",
                 "swim_stroke", "length_type"]


@dataclass
class ParsedActivity:
    """Eén geparste Garmin-activiteit: samenvatting + detaildata."""

    activity_key: str            # unieke sleutel (ISO-starttijd uit file_id)
    sport: str                   # running / cycling / swimming / ...
    sub_sport: str | None
    start_time: pd.Timestamp
    summary: dict                # ruwe session-velden (afstand, HR, enz.)
    records: pd.DataFrame        # seconde-data
    lengths: pd.DataFrame        # baandata (alleen zwemmen, anders leeg)
    source_file: str             # bestandsnaam waar dit uit kwam
    devices: list[dict] = field(default_factory=list)  # device_info-berichten
    file_manufacturer: str | None = None  # schrijver van het bestand (file_id)
    # Opnemend toestel (file_id.garmin_product/product):
    # de Garmin-sync kiest hiermee bij een dubbele opname
    # welk toestel voorgaat (fietscomputer boven horloge, zie tricoach.garmin_sync).
    file_product: str | None = None
    raw_data: bytes | None = None  # de originele FIT-bytes (voor het archief)

    @property
    def duration_s(self) -> float:
        """Actieve duur in seconden (timer-tijd, dus zonder pauzes)."""
        return self.summary.get("total_timer_time") or 0.0

    @property
    def is_indoor(self) -> bool:
        """Indoorsessie (trainer/virtueel)? Zie :func:`tricoach.power.is_indoor`."""
        from tricoach.power import is_indoor
        return is_indoor(self.sub_sport, self.file_manufacturer)

    @property
    def distance_m(self) -> float:
        return self.summary.get("total_distance") or 0.0


# Session-velden die we bewaren. Niet elk veld bestaat bij elke sport;
# ontbrekende velden worden None.
SESSION_FIELDS = [
    "sport", "sub_sport", "start_time",
    "total_timer_time", "total_elapsed_time", "total_distance",
    "avg_heart_rate", "max_heart_rate",
    "enhanced_avg_speed", "avg_speed", "enhanced_max_speed", "max_speed",
    "avg_cadence", "max_cadence", "avg_running_cadence",
    # Loopdynamiek van het horloge: cadans-fractie (rpm, ×2 erbij voor het
    # exacte spm-getal van Garmin Connect), staplengte (mm), grondcontacttijd
    # (ms), verticale oscillatie (mm) en verticale ratio (%). fitdecode heeft
    # de FIT-schaalfactoren dan al toegepast; omrekenen naar weergave-eenheden
    # gebeurt in tricoach.rundynamics.
    "avg_fractional_cadence",
    "avg_step_length", "avg_stance_time", "avg_stance_time_percent",
    "avg_vertical_oscillation", "avg_vertical_ratio",
    "total_ascent", "total_descent",
    "total_calories", "normalized_power", "avg_power", "max_power",
    # zwemspecifiek
    "pool_length", "num_lengths", "num_active_lengths",
    "total_strokes", "avg_stroke_distance",
]


def _value(frame: fitdecode.FitDataMessage, name: str):
    """Veilig één veldwaarde uit een FIT-bericht halen (None als het ontbreekt)."""
    try:
        return frame.get_value(name)
    except KeyError:
        return None


def _crop_to_session(df: pd.DataFrame, summary: dict) -> pd.DataFrame:
    """Beperk record/lengte-rijen tot het eigen tijdvenster van deze sessie
    en zet een eventuele afstandskolom terug op 0 bij de start ervan.

    Eén bestand kan meerdere sessies bevatten (multisport) waarvan de
    detailberichten niet netjes per sessie gescheiden zijn: record-berichten
    van een ander onderdeel lekken anders in, en het ``distance``-veld loopt
    door vanaf het begin van de hele opname in plaats van bij elke sessie
    weer bij 0 te beginnen (de loop na zwemmen+fietsen begint dan pas rond
    de 39 km i.p.v. bij 0) — dat breekt elke berekening die op een
    bij-0-beginnende afstand rekent (kilometersplits, bakstenen-
    benenanalyse). Alleen tijd-bijgesneden als er een echte sessiestart én
    -duur bekend zijn; de afstand wordt altijd genormaliseerd zodra de
    kolom bestaat, ook zonder tijdvenster.
    """
    if df.empty:
        return df
    eigen_start = summary.get("start_time")
    duur = summary.get("total_elapsed_time") or summary.get("total_timer_time")
    if eigen_start and duur:
        venster_start = pd.Timestamp(eigen_start)
        venster_einde = venster_start + pd.Timedelta(seconds=float(duur))
        df = df[(df["timestamp"] >= venster_start) & (df["timestamp"] <= venster_einde)]
    if "distance_m" in df.columns:
        basis = df["distance_m"].min()
        if pd.notna(basis) and basis:
            df = df.copy()
            df["distance_m"] = df["distance_m"] - basis
    return df


# Een sessie zonder één van deze velden heeft niets om op te trainen of te
# tonen (geen afstand, geen duur, geen hartslag) en wordt overgeslagen — maar
# altijd met een waarschuwing, nooit stilzwijgend. GPS hoort hier expliciet
# niet bij: zwemmen (bad én open water zonder fix) mist per definitie GPS en
# moet gewoon geïmporteerd worden.
USABILITY_FIELDS = ("total_distance", "total_timer_time",
                    "total_elapsed_time", "avg_heart_rate")


def parse_fit(stream, source_name: str) -> list[ParsedActivity]:
    """Parse één FIT-bestand (bestandsobject of pad) naar zijn activiteiten.

    Een gewoon bestand heeft één ``session``-bericht en levert dus één
    activiteit op. Een multisport-bestand levert er meerdere op — zie de
    moduledocstring. Geeft een lege lijst terug als het bestand geen enkele
    bruikbare sessie bevat (Garmin-exports kunnen ook settings- of
    monitoringbestanden zijn). Een sessie zonder sportveld of zonder enige
    bruikbare meting (afstand/duur/hartslag) wordt overgeslagen mét een
    zichtbare ``warnings.warn`` — nooit stilzwijgend.
    """
    session_rows: list[dict] = []
    time_created = None
    file_manufacturer = None
    file_product = None
    record_rows: list[dict] = []
    length_rows: list[dict] = []
    device_rows: list[dict] = []

    with fitdecode.FitReader(stream) as fit:
        for frame in fit:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue

            if frame.name == "file_id":
                time_created = _value(frame, "time_created")
                fabrikant = _value(frame, "manufacturer")
                if fabrikant is not None:
                    file_manufacturer = str(fabrikant)
                product = _value(frame, "garmin_product") or _value(frame, "product")
                if product is not None:
                    file_product = str(product)

            elif frame.name == "device_info":
                # Gekoppelde sensoren (vermogensmeter, trainer, HR-band):
                # nodig om de vermogensbron per sessie te kunnen vastleggen.
                row = {f: _value(frame, f) for f in DEVICE_FIELDS}
                if any(v is not None for v in row.values()):
                    device_rows.append(row)

            elif frame.name == "session":
                # Eigen dict per sessie: een multisport-bestand heeft er
                # meerdere achter elkaar (zwem/transition/fiets/transition/
                # loop) en die mogen elkaar niet overschrijven — dat was de
                # oorspronkelijke bug (alleen de laatste sessie overleefde).
                row = {}
                for f in SESSION_FIELDS:
                    val = _value(frame, f)
                    if val is not None:
                        row[f] = val
                session_rows.append(row)

            elif frame.name == "record":
                row = {}
                for fit_name, col in RECORD_FIELDS.items():
                    if col in row and row[col] is not None:
                        continue  # enhanced-variant had al een waarde
                    val = _value(frame, fit_name)
                    if val is not None:
                        row[col] = val
                if "timestamp" in row:
                    record_rows.append(row)

            elif frame.name == "length":
                row = {f: _value(frame, f) for f in LENGTH_FIELDS}
                # Alleen actieve banen tellen (geen rustpauzes aan de kant).
                if row.get("length_type") == "active":
                    length_rows.append(row)

    if not session_rows:
        return []

    all_records = pd.DataFrame(record_rows)
    if not all_records.empty:
        all_records["timestamp"] = pd.to_datetime(all_records["timestamp"])
        # GPS van semicircles naar graden; alleen als het horloge een fix had.
        for col in ("lat", "lon"):
            if col in all_records:
                all_records[col] = all_records[col] * SEMICIRCLE_TO_DEGREES
    all_lengths = pd.DataFrame(length_rows)
    if not all_lengths.empty:
        all_lengths["timestamp"] = pd.to_datetime(all_lengths["timestamp"])

    single = len(session_rows) == 1
    activities: list[ParsedActivity] = []
    for summary in session_rows:
        if "sport" not in summary:
            warnings.warn(
                f"{source_name}: sessie zonder sportveld overgeslagen "
                f"(start={summary.get('start_time')})")
            continue
        if not any(summary.get(f) for f in USABILITY_FIELDS):
            warnings.warn(
                f"{source_name}: sessie zonder afstand, duur of hartslag "
                f"overgeslagen (sport={summary.get('sport')}, "
                f"start={summary.get('start_time')})")
            continue

        start = pd.Timestamp(summary.get("start_time") or time_created)
        if single:
            # Bestaand gedrag ongewijzigd: de sleutel blijft op de
            # bestandsbrede time_created staan, zodat dedup van al
            # geïmporteerde sessies intact blijft.
            key = pd.Timestamp(time_created or start).isoformat()
        else:
            # Meerdere sessies delen dezelfde time_created (het opnamemoment
            # van de hele multisport-activiteit); de eigen sessiestart is
            # binnen dit bestand wél altijd uniek.
            key = start.isoformat()

        activities.append(ParsedActivity(
            activity_key=key,
            sport=str(summary["sport"]),
            sub_sport=str(summary.get("sub_sport")) if summary.get("sub_sport") else None,
            start_time=start,
            summary=summary,
            records=_crop_to_session(all_records, summary),
            lengths=_crop_to_session(all_lengths, summary),
            source_file=source_name,
            devices=device_rows,
            file_manufacturer=file_manufacturer,
            file_product=file_product,
        ))

    return activities


def parse_zip(zip_path: Path | str) -> list[ParsedActivity]:
    """Pak een Garmin-exportzip uit en parse alle FIT-bestanden erin.

    De zip wordt in het geheugen gelezen; er worden geen bestanden op schijf
    uitgepakt. Niet-FIT-bestanden worden overgeslagen. Eén bestand kan meer
    dan één activiteit opleveren (multisport, zie :func:`parse_fit`); die
    komen allemaal in de teruggegeven lijst terecht, elk met dezelfde
    originele bytes vast (``raw_data``), zodat de import-pipeline het
    onaangetaste origineel kan archiveren (zie :mod:`tricoach.archive`).
    """
    activities = []
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if not info.filename.lower().endswith(".fit"):
                continue
            data = zf.read(info)
            for act in parse_fit(io.BytesIO(data), source_name=info.filename):
                act.raw_data = data
                activities.append(act)
    return activities
