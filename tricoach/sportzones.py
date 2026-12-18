"""Sport-afhankelijke drempels en zone-indeling.

Eén drempel per sport, niet uitwisselbaar — dat is het uitgangspunt sinds
juli 2026. Daarvóór draaide de hele app op één LTHR voor álle sporten;
dat bleek te grof:

- **Hardlopen** — drempelhartslag (LTHR). Garmin schat die automatisch; de
  gebruikte waarde staat op de instellingenpagina en is handmatig te
  overschrijven. De zones volgen uit %LTHR (zie :mod:`tricoach.zones`).
- **Fietsen** — FTP in watt is de primaire maat zodra hij bekend is: de
  Coggan-vermogenszones (zie :mod:`tricoach.power`) zeggen bij fietsen meer
  dan hartslag, omdat HR traag reageert en meebeweegt met warmte en
  vermoeidheid. Zolang de FTP onbekend is — of een rit geen vermogensdata
  heeft (oude sessies, rit zonder vermogensmeter) — vallen we terug op
  hartslagzones op de **fiets-LTHR**. De vuistregel "5–10 bpm onder de
  loop-LTHR" is daarbij alleen een startwaarde: de eigen duurdata
  kunnen een andere waarde laten zien. Definitief
  vaststellen gebeurt met een 20-minutentest, die in één inspanning zowel de
  FTP als de fiets-LTHR oplevert (zie :mod:`tricoach.ramptest`).
- **Zwemmen** — geen drempel en geen zone-oordeel. Techniek is in opbouw en
  polshartslag onder water is onbetrouwbaar; er wordt op afstand, tempo per
  100 m en slagritme gestuurd (CSS staat er los naast als referentie).

Deze module is het ene punt waar "welke zone-indeling geldt voor deze sport,
en waarom" wordt beslist. Import, herberekening, de UI en de coach-prompt
lezen allemaal hiervandaan, zodat er nergens een tweede definitie ontstaat.

De drempels staan in ``config.yaml`` onder ``athlete.thresholds``::

    athlete:
      max_hr: 185
      zone_pct_lthr: [0.80, 0.89, 0.95, 1.00]
      thresholds:
        running:
          lthr: 160
          lthr_source: Garmin-schatting
        cycling:
          ftp: null
          lthr: 152

Configuraties van vóór die structuur (een platte ``athlete.lthr`` en
``athlete.ftp``) worden gewoon gelezen: elke accessor valt daarop terug, en
:func:`tricoach.config.normalize_athlete` zet ze bij het laden om.
"""

from dataclasses import dataclass
from datetime import date, timedelta

from tricoach.power import POWER_ZONE_NAMES, power_zone_bounds
from tricoach.zones import ZONE_NAMES, bounds_from_lthr

# De sporten die de app kent; alleen de eerste twee krijgen zones.
RUNNING = "running"
CYCLING = "cycling"
SWIMMING = "swimming"

# Wisselsessie (T1/T2) uit een multisport-.fit-bestand (zie
# tricoach.fit_parser); geen trainingssport, geen zone-oordeel.
TRANSITION = "transition"

# Terugval voor de loop-LTHR als er niets is ingesteld. Alleen een vangnet:
# normaal komt de waarde uit config.yaml.
DEFAULT_RUN_LTHR = 160

# De fiets-drempelhartslag ligt bij de meeste mensen 5–10 bpm lager dan bij
# lopen (minder spiermassa actief, geen verticale belasting). Zolang de
# gebruiker geen eigen fiets-LTHR heeft ingevuld, schatten we hem zo.
BIKE_LTHR_OFFSET = 8

# De drie manieren waarop een sessie beoordeeld kan worden.
METHOD_POWER = "power"   # %FTP, Coggan-vermogenszones (P1..P6)
METHOD_HR = "hr"         # %LTHR-hartslagzones (Z1..Z5)
METHOD_NONE = "none"     # geen zone-oordeel (zwemmen)


# ------------------------------------------------------------- accessors --

def _thresholds(athlete: dict, sport: str) -> dict:
    """Het drempelblok van één sport uit de athlete-config (leeg als het ontbreekt)."""
    return (athlete.get("thresholds") or {}).get(sport) or {}


def run_lthr(athlete: dict) -> int:
    """De drempelhartslag voor hardlopen (bpm).

    Leest ``thresholds.running.lthr``; valt terug op de oude platte
    ``athlete.lthr`` (configuraties van vóór de sport-afhankelijke drempels)
    en als laatste op :data:`DEFAULT_RUN_LTHR`.
    """
    waarde = _thresholds(athlete, RUNNING).get("lthr") or athlete.get("lthr")
    return int(waarde or DEFAULT_RUN_LTHR)


def run_lthr_source(athlete: dict) -> str | None:
    """Herkomst van de loop-LTHR ("Garmin-schatting", "handmatig"), of None.

    Puur documentatie voor de UI en de changelog: de gebruikte waarde is
    altijd die uit de config, ook als Garmin iets anders schat.
    """
    bron = _thresholds(athlete, RUNNING).get("lthr_source")
    return str(bron) if bron else None


def bike_lthr(athlete: dict) -> int:
    """De drempelhartslag voor fietsen (bpm).

    Terugval als er niets is ingesteld: de loop-LTHR min
    :data:`BIKE_LTHR_OFFSET`. Deze waarde is de secundaire maat voor fietsen —
    hij bepaalt de zones zolang er geen FTP is, en voor elke rit zonder
    vermogensdata.
    """
    waarde = _thresholds(athlete, CYCLING).get("lthr")
    return int(waarde) if waarde else run_lthr(athlete) - BIKE_LTHR_OFFSET


def bike_lthr_is_estimated(athlete: dict) -> bool:
    """Is de fiets-LTHR afgeleid van de loop-LTHR in plaats van ingesteld?"""
    return not _thresholds(athlete, CYCLING).get("lthr")


def ftp(athlete: dict) -> float | None:
    """De FTP (watt) voor fietsen, of None zolang die onbekend is.

    Leest ``thresholds.cycling.ftp``; valt terug op de oude platte
    ``athlete.ftp``. Een 0 of lege waarde geldt als "nog onbekend".
    """
    waarde = _thresholds(athlete, CYCLING).get("ftp")
    if waarde is None:
        waarde = athlete.get("ftp")
    return float(waarde) if waarde else None


def zone_pcts(athlete: dict) -> list[float] | None:
    """De %LTHR-fracties voor de hartslagzones (None = de standaardindeling)."""
    return athlete.get("zone_pct_lthr")


def lthr_for_sport(athlete: dict, sport: str) -> int | None:
    """De drempelhartslag die voor deze sport geldt; None bij zwemmen."""
    if sport == RUNNING:
        return run_lthr(athlete)
    if sport == CYCLING:
        return bike_lthr(athlete)
    return None


def hr_zone_bounds(athlete: dict, sport: str) -> list[int] | None:
    """De hartslagzonegrenzen (ondergrens Z2..Z5) voor één sport.

    ``None`` voor zwemmen: daar wordt bewust géén zone-oordeel geveld, dus er
    zijn ook geen grenzen. Voor lopen en fietsen komen de grenzen uit de eigen
    drempel van die sport en de gedeelde %LTHR-fracties.
    """
    drempel = lthr_for_sport(athlete, sport)
    if drempel is None:
        return None
    return bounds_from_lthr(drempel, zone_pcts(athlete))


def zone2_range(athlete: dict, sport: str) -> tuple[int, int] | None:
    """Het zone 2-bereik (onder-, bovengrens in bpm) voor één sport, of None.

    Dit is het bereik waarop de "tempo bij gelijke hartslag"-trend rekent —
    de belangrijkste voortgangsmaat voor lopen en fietsen.
    """
    bounds = hr_zone_bounds(athlete, sport)
    if bounds is None:
        return None
    return bounds[0], bounds[1] - 1


# ------------------------------------------------------------ zone-model --

@dataclass(frozen=True)
class ZoneModel:
    """Waarop wordt één sessie (of één sport) beoordeeld?

    Bundelt de methode, de gebruikte drempel en de zonegrenzen, zodat de UI,
    de herberekening en de coach-prompt allemaal hetzelfde verhaal vertellen.

    ``provisional`` markeert de tussenoplossing: fietsen op hartslagzones
    terwijl vermogen eigenlijk leidend hoort te zijn (FTP nog niet bekend).
    ``reason`` legt in één zin uit waarom deze indeling geldt.
    """

    sport: str
    method: str                  # METHOD_POWER / METHOD_HR / METHOD_NONE
    threshold: float | None      # FTP in W, of LTHR in bpm
    unit: str                    # "W", "bpm" of ""
    bounds: list[float]          # ondergrenzen Z2..Z5, of bovengrenzen P1..P5
    names: list[str]             # ZONE_NAMES of POWER_ZONE_NAMES
    provisional: bool = False
    reason: str = ""

    @property
    def has_zones(self) -> bool:
        """Krijgt deze sport/sessie überhaupt een zone-oordeel?"""
        return self.method != METHOD_NONE

    @property
    def method_label(self) -> str:
        """Korte omschrijving van de methode, voor labels en kopjes."""
        if self.method == METHOD_POWER:
            return "vermogen (%FTP, Coggan)"
        if self.method == METHOD_HR:
            return "hartslag (%LTHR)"
        return "geen zones"

    @property
    def threshold_label(self) -> str:
        """De gebruikte drempel als leesbare tekst, bijv. "FTP 240 W"."""
        if self.threshold is None:
            return "geen drempel"
        naam = "FTP" if self.method == METHOD_POWER else "LTHR"
        return f"{naam} {self.threshold:.0f} {self.unit}"

    def bounds_text(self) -> str:
        """De zonegrenzen als één regel, in de eenheid van de methode."""
        if self.method == METHOD_NONE:
            return "—"
        b = [round(x) for x in self.bounds]
        if self.method == METHOD_POWER:
            # Coggan-grenzen zijn bovengrenzen: alles boven de laatste is P6.
            delen = [f"{self.names[0]} <{b[0]}"]
            delen += [f"{self.names[i + 1]} {b[i]}–{b[i + 1]}"
                      for i in range(len(b) - 1)]
            delen.append(f"{self.names[-1]} >{b[-1]}")
            return " · ".join(delen) + f" {self.unit}"
        # HR-grenzen zijn ondergrenzen: alles onder de eerste is Z1.
        return (f"{self.names[1]} {b[0]}–{b[1] - 1} · "
                f"{self.names[2]} {b[1]}–{b[2] - 1} · "
                f"{self.names[3]} {b[2]}–{b[3] - 1} · "
                f"{self.names[4]} {b[3]}+")

    def summary(self) -> str:
        """Eén regel die methode, drempel, grenzen en kanttekening samenvat."""
        if self.method == METHOD_NONE:
            return f"geen zone-oordeel — {self.reason}"
        regel = f"{self.method_label}, {self.threshold_label} → {self.bounds_text()}"
        if self.reason:
            regel += f" ({self.reason})"
        return regel


def zone_model(athlete: dict, sport: str, has_power: bool = True) -> ZoneModel:
    """De zone-indeling die voor deze sport (en sessie) geldt.

    ``has_power`` zegt of de betreffende rit vermogensdata heeft; zet het op
    False voor een concrete rit zonder power (oude sessie, rit zonder
    vermogensmeter). Voor een algemene beschrijving van "hoe beoordelen we
    fietsen?" laat je het op True staan.

    De regels:

    - **zwemmen** → geen zones, altijd;
    - **hardlopen** → hartslagzones op de loop-LTHR;
    - **fietsen met FTP én vermogensdata** → Coggan-vermogenszones (primair);
    - **fietsen zonder FTP** → hartslagzones op de fiets-LTHR, gemarkeerd als
      tussenoplossing;
    - **fietsen met FTP maar zonder vermogensdata** → hartslagzones op de
      fiets-LTHR, zonder "tussenoplossing"-melding (de rit mist de data, niet
      de instelling);
    - **elke andere sport** (bijv. ``transition``, een wisselsessie uit een
      multisport-bestand) → geen zones. Zonder deze regel viel zo'n sessie
      terug op de hardloop-hartslagzones, puur omdat ze niet zwemmen of
      fietsen was — een wissel van vijf minuten hoort geen looptrainings-
      oordeel te krijgen.
    """
    if sport == SWIMMING:
        return ZoneModel(
            sport=sport, method=METHOD_NONE, threshold=None, unit="",
            bounds=[], names=[],
            reason="bij zwemmen sturen we op techniek, afstand en tempo per "
                   "100 m; polshartslag onder water is onbetrouwbaar",
        )

    if sport not in (RUNNING, CYCLING):
        return ZoneModel(
            sport=sport, method=METHOD_NONE, threshold=None, unit="",
            bounds=[], names=[],
            reason="geen trainingssport — geen zone-oordeel van toepassing",
        )

    if sport == CYCLING:
        watt = ftp(athlete)
        if watt and has_power:
            return ZoneModel(
                sport=sport, method=METHOD_POWER, threshold=watt, unit="W",
                bounds=power_zone_bounds(watt), names=list(POWER_ZONE_NAMES),
                reason="vermogen is bij fietsen de primaire intensiteitsmaat",
            )
        hr = bike_lthr(athlete)
        bounds = bounds_from_lthr(hr, zone_pcts(athlete))
        if watt:
            reden = ("deze rit heeft geen vermogensdata, dus hartslagzones op "
                     "de fiets-LTHR")
        else:
            reden = ("tussenoplossing: FTP nog onbekend, dus voorlopig "
                     "hartslagzones op de fiets-LTHR")
        return ZoneModel(
            sport=sport, method=METHOD_HR, threshold=hr, unit="bpm",
            bounds=list(bounds), names=list(ZONE_NAMES),
            provisional=not watt, reason=reden,
        )

    hr = run_lthr(athlete)
    return ZoneModel(
        sport=sport, method=METHOD_HR, threshold=hr, unit="bpm",
        bounds=list(bounds_from_lthr(hr, zone_pcts(athlete))),
        names=list(ZONE_NAMES),
        reason="hartslag is bij hardlopen de leidende intensiteitsmaat",
    )


def zone_overview(athlete: dict) -> list[ZoneModel]:
    """De actuele zone-indeling per sport, voor een overzicht in de UI/prompt."""
    return [zone_model(athlete, sport) for sport in (RUNNING, CYCLING, SWIMMING)]


def zone_overview_text(athlete: dict) -> str:
    """Het zone-overzicht per sport als markdown-lijst (UI en coach-prompt)."""
    from tricoach.formatting import sport_label  # hier tegen een circulaire import

    return "\n".join(
        f"- **{sport_label(m.sport)}:** {m.summary()}" for m in zone_overview(athlete)
    )


# --------------------------------------------------- voorlopige drempels --

# Een drempel die op een schatting rust (Garmin-detectie, een vuistregel of
# een afleiding uit duurdata) verdient een houdbaarheidsdatum: hij hoort
# heroverwogen te worden zodra er een echte test is of de schatting verschuift.
# Standaard herzien we na 8 weken — midden in het 4–12 weken-venster waarin
# Garmin een drempelschatting typisch bijstelt.
REVIEW_WEEKS_DEFAULT = 8


def _review_suffix(blok: dict, sleutel: str, vandaag: date) -> str:
    """De staart van een voorlopig-regel: de herzieningsdatum of het verstrijken."""
    datum = blok.get(sleutel)
    if not datum:
        return ""
    datum = date.fromisoformat(str(datum))
    if vandaag >= datum:
        return (f" — de herzieningsdatum ({datum:%d-%m-%Y}) is verstreken; "
                "tijd om hem te toetsen")
    weken = (datum - vandaag).days // 7
    return f" — herzien rond {datum:%d-%m-%Y} (over ~{weken} weken)"


# ------------------------------------------------------------- herkomst --
# Waar komt een fiets-drempel vandaan? Naast de waarde staan in het
# cycling-blok de bron, de testdatum, een notitie en de volgende geplande
# test — voor de FTP met prefix ``ftp_``, voor de fiets-LTHR met ``lthr_``::
#
#     cycling:
#       ftp: 240.0
#       ftp_source: ramp_test        # ramp_test | test_20min | estimate | manual
#       ftp_tested_on: '2026-03-02'
#       ftp_note: indoor trainer
#       ftp_next_test_due: '2026-05-11'
#
# Een geteste drempel geldt als vastgesteld zolang de test minder dan
# TEST_VALID_WEEKS oud is of de volgende test nog in de toekomst gepland
# staat. De coach maakt er dan geen voorbehoud bij en vraagt geen hertest;
# een geplande test is een planningsfeit, geen gebrek. Deze velden vervangen
# de oudere ``provisional``-vlaggen voor fietsen (die bleven na een echte
# test staan en lieten de coach een ramptest vragen die al gereden was).

SOURCE_RAMP = "ramp_test"
SOURCE_20MIN = "test_20min"
SOURCE_ESTIMATE = "estimate"
SOURCE_MANUAL = "manual"
SOURCE_LABELS = {
    SOURCE_RAMP: "ramptest",
    SOURCE_20MIN: "20-minutentest",
    SOURCE_ESTIMATE: "schatting",
    SOURCE_MANUAL: "handmatig ingevuld",
}
TEST_SOURCES = (SOURCE_RAMP, SOURCE_20MIN)
TEST_VALID_WEEKS = 12

KIND_FTP = "ftp"
KIND_LTHR = "lthr"
_ORIGIN_FIELDS = ("source", "tested_on", "note", "next_test_due")


def _as_date(waarde) -> date | None:
    """Een datum uit de config (YAML levert een date of een ISO-string)."""
    if not waarde:
        return None
    if isinstance(waarde, date):
        return waarde
    return date.fromisoformat(str(waarde)[:10])


@dataclass(frozen=True)
class ThresholdOrigin:
    """Herkomst van één fiets-drempel (FTP of fiets-LTHR)."""

    kind: str
    value: float | None
    source: str | None = None
    tested_on: date | None = None
    note: str | None = None
    next_test_due: date | None = None

    @property
    def label(self) -> str:
        return "FTP" if self.kind == KIND_FTP else "fiets-LTHR"

    @property
    def value_text(self) -> str:
        eenheid = "W" if self.kind == KIND_FTP else "bpm"
        return f"{self.value:.0f} {eenheid}" if self.value else "onbekend"

    @property
    def is_test(self) -> bool:
        return self.source in TEST_SOURCES

    @property
    def is_unverified(self) -> bool:
        """Handmatig ingevuld of geschat: alleen dán is een voorbehoud op zijn plaats."""
        return self.source in (SOURCE_ESTIMATE, SOURCE_MANUAL)

    @property
    def test_week(self) -> date | None:
        """De maandag van de week waarin de volgende test gepland staat."""
        if not self.next_test_due:
            return None
        return self.next_test_due - timedelta(days=self.next_test_due.weekday())

    def is_validated(self, today: date) -> bool:
        """Getest en nog geldig: test < 12 weken oud, of volgende test gepland."""
        if not self.is_test:
            return False
        recent = (self.tested_on is not None
                  and today - self.tested_on < timedelta(weeks=TEST_VALID_WEEKS))
        gepland = self.next_test_due is not None and self.next_test_due > today
        return recent or gepland

    def test_due(self, today: date) -> bool:
        """Is een (her)test aan de beurt? Niet zolang er een in de toekomst gepland staat."""
        if self.is_validated(today):
            return False
        return self.next_test_due is None or self.next_test_due <= today

    def describe(self) -> str:
        """Bijv. "ramptest 2026-03-02 (indoor trainer); volgende test gepland week van 2026-05-11"."""
        if not self.source:
            tekst = "bron niet vastgelegd"
        else:
            tekst = SOURCE_LABELS.get(self.source, self.source)
            if self.tested_on:
                tekst += (f" {self.tested_on:%Y-%m-%d}" if self.is_test
                          else f" op {self.tested_on:%Y-%m-%d}")
        if self.note:
            tekst += f" ({self.note})"
        if self.test_week:
            tekst += f"; volgende test gepland week van {self.test_week:%Y-%m-%d}"
        return tekst


def threshold_origin(athlete: dict, kind: str) -> ThresholdOrigin:
    """De herkomst van de FTP (``kind="ftp"``) of de fiets-LTHR (``"lthr"``)."""
    blok = _thresholds(athlete, CYCLING)
    if kind == KIND_FTP:
        waarde = ftp(athlete)
    else:
        waarde = None if bike_lthr_is_estimated(athlete) else bike_lthr(athlete)
    bron = blok.get(f"{kind}_source")
    return ThresholdOrigin(
        kind=kind,
        value=waarde,
        source=str(bron) if bron else None,
        tested_on=_as_date(blok.get(f"{kind}_tested_on")),
        note=str(blok.get(f"{kind}_note") or "").strip() or None,
        next_test_due=_as_date(blok.get(f"{kind}_next_test_due")),
    )


def set_threshold_origin(athlete: dict, kind: str, source: str | None,
                         tested_on: date | None = None, note: str | None = None,
                         next_test_due: date | None = None) -> dict:
    """Leg de herkomst van een fiets-drempel vast (lege velden worden gewist).

    Ruimt meteen de oude ``provisional``-vlaggen van die drempel op: de bron
    zegt nu zelf of het een meting of een schatting is.
    """
    blok = athlete.setdefault("thresholds", {}).setdefault(CYCLING, {})
    waarden = {"source": source, "tested_on": tested_on,
               "note": (note or "").strip() or None, "next_test_due": next_test_due}
    for veld in _ORIGIN_FIELDS:
        sleutel = f"{kind}_{veld}"
        waarde = waarden[veld]
        if waarde:
            blok[sleutel] = str(waarde)
        else:
            blok.pop(sleutel, None)
    prefix = "" if kind == KIND_LTHR else "ftp_"
    for sleutel in ("provisional", "review_reason", "review_after"):
        blok.pop(f"{prefix}{sleutel}", None)
    return athlete


def _origin_note(o: ThresholdOrigin, today: date) -> str | None:
    """De voorbehoud-regel voor één drempel met vastgelegde bron, of None."""
    if not o.value or o.is_validated(today):
        return None
    if o.is_unverified:
        bron = "een schatting" if o.source == SOURCE_ESTIMATE else SOURCE_LABELS[o.source]
        regel = (f"De {o.label} ({o.value_text}) is {bron}, "
                 "niet uit een test afgeleid")
        if o.note:
            regel += f": {o.note}"
    else:
        regel = f"De {o.label} ({o.value_text}) rust op een {o.describe()}"
        if o.tested_on:
            regel += f", ouder dan {TEST_VALID_WEEKS} weken"
    if o.test_week and o.next_test_due > today:
        regel += f"; een test staat gepland in de week van {o.test_week:%Y-%m-%d}"
    elif o.test_week:
        regel += f"; de geplande test (week van {o.test_week:%Y-%m-%d}) is aan de beurt"
    elif o.test_due(today):
        regel += "; een hertest is zinvol" if o.is_test else "; een test is zinvol"
    return regel + "."


def threshold_origin_text(athlete: dict, today: date | None = None) -> str:
    """Herkomst van de fietsdrempels als promptblok, met per drempel de status.

    Zegt bij een geldige test expliciet dat er geen voorbehoud en geen
    testverzoek bij hoort; eerdere feedback die dat wel deed, is daarmee
    achterhaald.
    """
    vandaag = today or date.today()
    regels = ["Herkomst van de fietsdrempels:"]
    for kind in (KIND_FTP, KIND_LTHR):
        o = threshold_origin(athlete, kind)
        if not o.value:
            continue
        regel = f"- {o.label} {o.value_text}: {o.describe()}."
        if o.is_validated(vandaag):
            regel += (" Status: met een test vastgesteld en geldig — behandel "
                      "deze waarde als gemeten, maak er geen voorbehoud bij en "
                      "vraag niet om een nieuwe test. Wat eerdere feedback daar "
                      "anders over zei, is achterhaald.")
            if o.test_week:
                regel += (" De geplande test is alleen een planningsfeit "
                          f"(week van {o.test_week:%Y-%m-%d}).")
        elif o.source:
            regel += f" Status: {_origin_note(o, vandaag)}"
        regels.append(regel)
    return "\n".join(regels) if len(regels) > 1 else ""


# Promptregel voor de coach (feedback én advies) over de herkomst van de
# fietsdrempels; hoort bij threshold_origin_text hierboven.
ORIGIN_PROMPT_RULE = (
    "- Herkomst van de fietsdrempels (FTP, fiets-LTHR): de context zegt per "
    "drempel de bron (ramptest, 20-minutentest, schatting of handmatig "
    "ingevuld), de testdatum en wanneer de volgende test gepland staat. Is de "
    "bron een test (ramptest of 20-minutentest) van minder dan "
    f"{TEST_VALID_WEEKS} weken oud, óf staat de volgende test nog in de "
    "toekomst gepland, dan is de drempel vastgesteld: noem hem NOOIT "
    "'handmatig', 'voorlopig' of 'niet gevalideerd' en vraag niet om een "
    "ramptest of andere test. Een geplande hertest mag je noemen als "
    "planningsfeit ('de volgende ramptest staat gepland in de week van …'), "
    "nooit als gebrek. Stel alleen een (her)test voor als de laatste test "
    f"ouder is dan {TEST_VALID_WEEKS} weken en er geen volgende test gepland "
    "staat, of als ritten duidelijk niet kloppen met de drempel — bijvoorbeeld "
    "een beste 20-minutenvermogen ruim boven de FTP, of een lange rit met een "
    "NP structureel boven de FTP; noem dan concreet welke rit en welk cijfer. "
    "Het onderscheid tussen een geteste en een handmatig ingevulde of "
    "geschatte waarde noem je alleen als de bron 'handmatig ingevuld' of "
    "'schatting' is.\n"
)


def threshold_notes(athlete: dict, today: date | None = None) -> list[str]:
    """Waarschuwingen over drempels die als voorlopig zijn gemarkeerd.

    Een drempelblok kan ``provisional: true`` bevatten (voor de LTHR) en/of
    ``ftp_provisional: true``, elk met een eigen ``review_reason`` /
    ``ftp_review_reason`` en ``review_after`` / ``ftp_review_after``. Zolang
    zo'n vlag staat, gaat er een regel mee naar de UI en de coach-prompt: het
    cijfer is een werkaanname, geen meting. Is de herzieningsdatum verstreken,
    dan wordt de regel dringender.

    Lege lijst = alle drempels gelden als vastgesteld.
    """
    vandaag = today or date.today()
    regels = []
    fiets = _thresholds(athlete, CYCLING)
    for sport, label in ((RUNNING, "loop-LTHR"), (CYCLING, "fiets-LTHR")):
        blok = _thresholds(athlete, sport)
        if sport == CYCLING and fiets.get("lthr_source"):
            # Vastgelegde herkomst gaat vóór de oude provisional-vlag.
            notitie = _origin_note(threshold_origin(athlete, KIND_LTHR), vandaag)
            if notitie:
                regels.append(notitie)
            continue
        if not blok.get("provisional"):
            continue
        reden = blok.get("review_reason") or "rust op een schatting"
        regels.append(
            f"De {label} ({blok.get('lthr')} bpm) is voorlopig: {reden}"
            + _review_suffix(blok, "review_after", vandaag) + "."
        )

    # De FTP heeft een eigen markering: hij bepaalt de primaire zone-indeling
    # voor fietsen, dus een geschatte FTP moet net zo hard opvallen. Een
    # vastgelegde bron (ftp_source) is leidend: een geldige test geeft géén
    # regel, handmatig/geschat of een verlopen test wel.
    if fiets.get("ftp_source"):
        notitie = _origin_note(threshold_origin(athlete, KIND_FTP), vandaag)
        if notitie:
            regels.append(notitie)
    elif fiets.get("ftp") and fiets.get("ftp_provisional"):
        reden = (fiets.get("ftp_review_reason")
                 or "niet uit een echte test afgeleid")
        regels.append(
            f"De FTP ({float(fiets['ftp']):.0f} W) is voorlopig: {reden}"
            + _review_suffix(fiets, "ftp_review_after", vandaag) + "."
        )
    return regels


def mark_provisional(athlete: dict, sport: str, reason: str,
                     review_after: date | None = None,
                     weeks: int = REVIEW_WEEKS_DEFAULT,
                     kind: str = "lthr") -> dict:
    """Markeer een drempel als voorlopig, met herzieningsdatum.

    ``kind`` is ``"lthr"`` (standaard) of ``"ftp"``. Zonder ``review_after``
    wordt de datum ``weeks`` weken vooruit gezet. Past ``athlete`` ter plekke
    aan en geeft het terug.
    """
    prefix = "" if kind == "lthr" else "ftp_"
    blok = athlete.setdefault("thresholds", {}).setdefault(sport, {})
    blok[f"{prefix}provisional"] = True
    blok[f"{prefix}review_reason"] = reason
    blok[f"{prefix}review_after"] = str(
        review_after or date.today() + timedelta(weeks=weeks))
    return athlete


def clear_provisional(athlete: dict, sport: str, kind: str = "lthr") -> dict:
    """Haal een voorlopig-markering weg (er is nu een echte meting)."""
    prefix = "" if kind == "lthr" else "ftp_"
    blok = (athlete.get("thresholds") or {}).get(sport) or {}
    for sleutel in ("provisional", "review_reason", "review_after"):
        blok.pop(f"{prefix}{sleutel}", None)
    return athlete


# ------------------------------------------------------------- schrijven --

def set_thresholds(athlete: dict, run_lthr_value: int, bike_lthr_value: int,
                   ftp_value: float | None,
                   run_lthr_source_value: str | None = None) -> dict:
    """Schrijf de drempels in de genormaliseerde structuur terug in ``athlete``.

    Wist meteen de oude platte ``lthr``/``ftp``-velden, zodat er maar één bron
    van waarheid overblijft. Geeft hetzelfde (aangepaste) dict terug.
    """
    thresholds = athlete.setdefault("thresholds", {})
    running = thresholds.setdefault(RUNNING, {})
    running["lthr"] = int(run_lthr_value)
    if run_lthr_source_value:
        running["lthr_source"] = run_lthr_source_value
    cycling = thresholds.setdefault(CYCLING, {})
    cycling["lthr"] = int(bike_lthr_value)
    cycling["ftp"] = float(ftp_value) if ftp_value else None
    athlete.pop("lthr", None)
    athlete.pop("ftp", None)
    return athlete
