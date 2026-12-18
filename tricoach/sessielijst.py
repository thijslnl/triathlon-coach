"""Sessie-overzicht als kaartenlijst (zoals Garmin Connect's activiteitenlijst).

Pure logica voor de 🔍 Sessie-tab: titel en ondertitel per sessie, de
sportspecifieke kerncijfers op elke kaart, en per kerncijfer hoe de sessie
zich verhoudt tot je andere sessies van dezelfde sport in de 30 dagen ervoor.

Die verhouding is bewust **geen oordeel**: een korte, rustige loop is niet
slechter dan een lange. De kleur loopt daarom van groen (minder/korter/
langzamer dan gebruikelijk) via amber naar oranje (meer/langer/sneller), nooit
naar rood. Transport-ritjes en wisselsessies krijgen geen vergelijking en
tellen ook niet mee als referentie.

De Streamlit-opmaak (klikbare kaart, navigatie) zit in ``app.py``; hier staat
alleen wat zonder UI te testen is, inclusief de kaart-HTML.
"""

from __future__ import annotations

import hashlib
import html
from dataclasses import dataclass

import numpy as np
import pandas as pd

from tricoach.formatting import (
    GEEN_WAARDE, effective_speed_ms, fmt_aantal, fmt_duration, fmt_pace_per_100m,
    fmt_pace_per_km, fmt_speed_kmh,
)
from tricoach.transport import is_transport

VERGELIJK_DAGEN = 30
MIN_LAATSTE = 5      # minder in die 30 dagen: aangevuld tot je laatste 5 van die sport
MIN_REFERENTIE = 3   # minder andere sessies: geen kleurindicatie
PER_PAGINA = 25

SPORT_ICOON = {"running": "🏃", "cycling": "🚴", "swimming": "🏊",
               "walking": "🚶", "transition": "🔁"}

# Filterknoppen bovenaan het overzicht -> welke sporten erbij horen
# (None = alles; "overig" = alles buiten de drie triatlonsporten).
FILTERS = {"Alle": None, "🏃 Lopen": {"running"}, "🚴 Fietsen": {"cycling"},
           "🏊 Zwemmen": {"swimming"}, "Overig": "overig"}
_TRIATLON = {"running", "cycling", "swimming"}

# Meervoud voor in de tooltip ("4 van je 6 andere loopsessies ...").
_MEERVOUD = {"running": "loopsessies", "cycling": "ritten", "swimming": "zwemsessies",
             "walking": "wandelingen"}

# Kleurstops groen -> amber -> oranje (licht én donker leesbaar; geen rood).
_STOPS = [(0.0, (0x1b, 0xaf, 0x7a)), (0.5, (0xed, 0xa1, 0x00)), (1.0, (0xeb, 0x68, 0x34))]


@dataclass
class Stat:
    sleutel: str      # kolom in de waardentabel (zie stat_waarden)
    label: str        # bijschrift onder de waarde, bijv. "Gem. tempo"
    tekst: str        # opgemaakte waarde
    lager: str        # vergelijkingswoord voor "minder", bijv. "korter"


@dataclass
class Positie:
    p: float          # 0..1: aandeel van de referentie dat lager lag (ties half)
    n_lager: int
    n: int
    periode: bool = True  # True = "de 30 dagen ervoor", False = "je laatste n"


# ------------------------------------------------------------ titels --------

def dagdeel(ts: pd.Timestamp) -> str:
    uur = ts.hour
    if uur < 6:
        return "Nacht"
    if uur < 12:
        return "Ochtend"
    if uur < 18:
        return "Middag"
    return "Avond"


def _binnen(row) -> bool:
    # is_indoor is NaN bij alles behalve fietsen — bool(NaN) zou True zijn.
    return _num(row.get("is_indoor")) == 1.0 or row.get("sub_sport") == "virtual_activity"


def sessie_titel(row) -> str:
    """De Garmin-naam ("Utrecht Hardlopen") of anders dagdeel + sport ("Ochtendloop")."""
    naam = row.get("activity_name")
    if isinstance(naam, str) and naam.strip():
        return naam.strip()
    sport = row["sport"]
    if sport == "transition":
        return "Wissel"
    woord = {"running": "loop", "cycling": "rit", "swimming": "zwemmen",
             "walking": "wandeling"}.get(sport, "training")
    return dagdeel(row["start_time"]) + woord


def sessie_subtitel(row) -> str:
    """Soort sessie, zoals Garmin's grijze regel onder de naam."""
    sport, sub = row["sport"], row.get("sub_sport")
    if sport == "running":
        if sub == "virtual_activity":
            return "Loopband (virtueel)"
        return "Loopband" if _binnen(row) or sub in ("treadmill", "indoor_running") else "Hardlopen"
    if sport == "cycling":
        if _binnen(row):
            return "Binnen (virtueel)" if sub == "virtual_activity" else "Binnen (trainer)"
        return {"road": "Wegfietsen", "mountain": "Mountainbike",
                "gravel_cycling": "Gravel"}.get(sub, "Fietsen")
    if sport == "swimming":
        if sub == "open_water":
            return "Open water"
        baan = row.get("pool_length")
        return f"Zwembad · {baan:.0f} m" if baan and not pd.isna(baan) else "Zwembad"
    if sport == "walking":
        return "Wandelen"
    if sport == "transition":
        return "Wissel (multisport)"
    return str(sport).capitalize()


def kaart_id(activity_key: str) -> str:
    """Korte, CSS-veilige id voor een sessiekaart (Streamlit-key en anker)."""
    return "sk_" + hashlib.md5(activity_key.encode()).hexdigest()[:12]


# --------------------------------------------------------- kerncijfers ------

def _num(v) -> float | None:
    if v is None:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(v) else v


def stat_waarden(acts: pd.DataFrame, zwem_actief: dict | None = None) -> pd.DataFrame:
    """Per sessie de numerieke waarde van elk mogelijk kerncijfer.

    Index = activity_key. Snelheid is op actieve tijd (zie
    :func:`tricoach.formatting.effective_speed_ms`), zodat hoger = sneller
    voor elke sport geldt — ook voor tempo-weergaven als min/km.
    """
    def snelheid(r):
        try:
            return effective_speed_ms(r, zwem_actief)
        except Exception:
            return None

    df = pd.DataFrame({
        "afstand": acts["distance_m"].astype(float),
        "tijd": acts["duration_s"].astype(float),
        "snelheid": acts.apply(snelheid, axis=1).astype(float),
        "stijging": acts["total_ascent"].astype(float),
        "hs": acts["avg_hr"].astype(float),
        "vermogen": acts["avg_power"].astype(float),
        "kcal": acts["calories"].astype(float),
    })
    df.index = acts["activity_key"].to_numpy()
    # Geen afstand = geen tempo; 0 m stijging binnen is geen echte waarde.
    df.loc[df["afstand"].fillna(0) <= 0, ["afstand", "snelheid"]] = np.nan
    return df


def _tempo_tekst(sport: str, speed: float | None) -> str:
    if sport in ("running", "walking"):
        return fmt_pace_per_km(speed)
    if sport == "cycling":
        return fmt_speed_kmh(speed).replace("km/h", "km/u")
    return fmt_pace_per_100m(speed)


def kaart_stats(row, w: pd.Series) -> list[Stat]:
    """De (max. 5) kerncijfers op de kaart, per sport in Garmin-volgorde.

    ``w`` is de rij van deze sessie uit :func:`stat_waarden`. Ontbrekende
    waarden vallen weg, zodat de volgende kandidaat doorschuift (een binnenrit
    zonder hoogtemeters toont dan bijv. vermogen én hartslag).
    """
    sport = row["sport"]
    zwem = sport == "swimming"
    tempo_woord = "Gem. snelheid" if sport == "cycling" else "Gem. tempo"

    def afstand():
        if zwem:
            return Stat("afstand", "Afstand", f"{fmt_aantal(w['afstand'])} m", "korter")
        return Stat("afstand", "Afstand", f"{w['afstand'] / 1000:.2f} km", "korter")

    kandidaten = {
        "afstand": afstand,
        "tijd": lambda: Stat("tijd", "Tijd", fmt_duration(w["tijd"]), "korter"),
        "snelheid": lambda: Stat("snelheid", tempo_woord,
                                 _tempo_tekst(sport, w["snelheid"]), "langzamer"),
        "stijging": lambda: Stat("stijging", "Stijging", f"{w['stijging']:.0f} m", "vlakker"),
        "vermogen": lambda: Stat("vermogen", "Gem. vermogen", f"{w['vermogen']:.0f} W", "lager"),
        "hs": lambda: Stat("hs", "Gem. HS", f"{w['hs']:.0f} bpm", "lager"),
        "kcal": lambda: Stat("kcal", "Calorieën", f"{w['kcal']:.0f}", "lager"),
    }
    volgorde = {
        "running": ["afstand", "tijd", "snelheid", "stijging", "hs"],
        "cycling": ["afstand", "tijd", "snelheid", "stijging", "vermogen", "hs"],
        "swimming": ["afstand", "tijd", "snelheid", "hs", "kcal"],
        "walking": ["afstand", "tijd", "snelheid", "hs", "kcal"],
    }.get(sport, ["tijd", "afstand", "hs", "kcal"])

    stats = []
    for sleutel in volgorde:
        waarde = _num(w.get(sleutel))
        if waarde is None:
            continue
        if sleutel == "stijging" and (waarde <= 0 or _binnen(row)):
            continue
        stats.append(kandidaten[sleutel]())
        if len(stats) == 5:
            break
    return stats


# -------------------------------------------------------- vergelijking ------

def referentie_masker(acts: pd.DataFrame) -> pd.Series:
    """Welke sessies tellen mee als vergelijkingsmateriaal (index = activity_key)."""
    telt = ~acts.apply(is_transport, axis=1) & (acts["sport"] != "transition")
    telt.index = acts["activity_key"].to_numpy()
    return telt


def positie(acts: pd.DataFrame, waarden: pd.DataFrame, telt: pd.Series,
            row, sleutel: str, dagen: int = VERGELIJK_DAGEN) -> Positie | None:
    """Waar valt deze sessie t.o.v. dezelfde sport in de ``dagen`` ervoor?

    Sporten die je minder vaak doet (zwemmen, wandelen) hebben in 30 dagen te
    weinig vergelijkingsmateriaal; dan wordt aangevuld tot je laatste
    :data:`MIN_LAATSTE` sessies van die sport. None als de sessie zelf niet
    meedoet (transport/wissel), de waarde ontbreekt, of er minder dan
    :data:`MIN_REFERENTIE` vergelijkbare sessies zijn.
    """
    key = row["activity_key"]
    eigen = _num(waarden.at[key, sleutel])
    if eigen is None or not telt.get(key, False):
        return None
    t = row["start_time"]
    eerder = ((acts["sport"] == row["sport"]).to_numpy()
              & telt.reindex(acts["activity_key"]).fillna(False).to_numpy(dtype=bool)
              & (acts["start_time"] < t).to_numpy())
    if sleutel == "snelheid":
        # Tempo/snelheid: binnen alleen met binnen, buiten met buiten.
        binnen = (acts["is_indoor"].fillna(0) == 1).to_numpy()
        eerder &= binnen if _binnen(row) else ~binnen
    kand = acts.loc[eerder, ["activity_key", "start_time"]].copy()
    kand["w"] = waarden.loc[kand["activity_key"].to_numpy(), sleutel].to_numpy()
    kand = kand.dropna(subset=["w"]).sort_values("start_time", ascending=False)
    in_periode = kand[kand["start_time"] >= t - pd.Timedelta(days=dagen)]
    periode = len(in_periode) >= MIN_LAATSTE
    ref = (in_periode if periode else kand.head(MIN_LAATSTE))["w"]
    n = int(ref.size)
    if n < MIN_REFERENTIE:
        return None
    lager = int((ref < eigen).sum())
    gelijk = int((ref == eigen).sum())
    return Positie(p=(lager + 0.5 * gelijk) / n, n_lager=lager, n=n, periode=periode)


def kleur(p: float) -> str:
    """Groen (0) -> amber (0,5) -> oranje (1) als hex."""
    p = min(max(float(p), 0.0), 1.0)
    for (p0, c0), (p1, c1) in zip(_STOPS, _STOPS[1:]):
        if p <= p1:
            f = (p - p0) / (p1 - p0)
            rgb = [round(a + (b - a) * f) for a, b in zip(c0, c1)]
            return "#{:02x}{:02x}{:02x}".format(*rgb)
    return "#{:02x}{:02x}{:02x}".format(*_STOPS[-1][1])


def positie_tekst(row, stat: Stat, pos: Positie) -> str:
    meervoud = _MEERVOUD.get(row["sport"], "sessies")
    if pos.periode:
        groep = f"{pos.n} andere {meervoud} in de {VERGELIJK_DAGEN} dagen ervoor"
    else:
        groep = f"laatste {pos.n} {meervoud} hiervoor"
    return f"{stat.label}: {pos.n_lager} van je {groep} waren {stat.lager}"


# --------------------------------------------------------------- HTML -------

MAANDEN = ["jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt",
           "nov", "dec"]

KAART_CSS = """
<style>
.tk-kaart{display:grid;grid-template-columns:2.8rem 3.6rem minmax(9rem,1.3fr) 3.2fr;
  align-items:center;gap:0 1rem;padding-bottom:.9rem;}
.tk-icoon{width:2.8rem;height:2.8rem;border-radius:50%;display:flex;align-items:center;
  justify-content:center;font-size:1.4rem;}
.tk-datum{text-align:right;line-height:1.15;}
.tk-dag{font-size:1.1rem;white-space:nowrap;}
.tk-jaar{font-size:.72rem;opacity:.6;}
.tk-titel{font-size:1.08rem;font-weight:600;line-height:1.25;}
.tk-sub{font-size:.68rem;letter-spacing:.05em;text-transform:uppercase;opacity:.62;
  margin-top:.15rem;}
.tk-badge{display:inline-block;font-size:.66rem;padding:0 .4rem;margin-left:.35rem;
  border-radius:.6rem;background:rgba(127,127,127,.16);text-transform:none;letter-spacing:0;}
.tk-notitie{font-size:.78rem;opacity:.7;margin-top:.2rem;font-style:italic;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:24rem;}
.tk-stats{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:.4rem .8rem;}
.tk-waarde{font-size:1.05rem;font-variant-numeric:tabular-nums;white-space:nowrap;}
.tk-label{font-size:.64rem;text-transform:uppercase;letter-spacing:.04em;opacity:.6;}
.tk-meter{height:4px;border-radius:2px;background:rgba(127,127,127,.18);
  margin:.15rem 0 .25rem;max-width:4.5rem;overflow:hidden;}
.tk-meter span{display:block;height:100%;border-radius:2px;}
.tk-gedimd{opacity:.5;}
.tk-legenda{display:inline-block;width:4.5rem;height:4px;border-radius:2px;
  vertical-align:middle;margin:0 .3rem;
  background:linear-gradient(90deg,#1baf7a,#eda100,#eb6834);}
@media (max-width: 900px){
  .tk-kaart{grid-template-columns:2.4rem 3rem 1fr;gap:.5rem .7rem;}
  .tk-icoon{width:2.4rem;height:2.4rem;font-size:1.2rem;}
  .tk-stats{grid-column:1/-1;grid-template-columns:repeat(3,minmax(0,1fr));
    margin-top:.5rem;}
}
/* De hele kaart is klikbaar: de Streamlit-knop ligt onzichtbaar over de kaart. */
[class*="st-key-sk_"]{position:relative;transition:background .15s;}
[class*="st-key-sk_"]:hover{background:rgba(127,127,127,.07);}
[class*="st-key-sk_"] [data-testid="stElementContainer"]:has(.stButton){
  position:absolute;inset:0;z-index:3;margin:0;}
[class*="st-key-sk_"] .stButton,[class*="st-key-sk_"] .stButton button{
  width:100%;height:100%;opacity:0;cursor:pointer;}
</style>
"""


def _hex_alpha(hexkleur: str, alpha: float) -> str:
    h = hexkleur.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return f"rgba({r},{g},{b},{alpha})"


def kaart_html(row, stats: list[Stat], posities: list[Positie | None],
               sportkleur: str, badges: list[str] | None = None) -> str:
    """De kaart als één regel HTML (geen inspringing: markdown leest die als code)."""
    t = row["start_time"]
    gedimd = is_transport(row)
    icoon = SPORT_ICOON.get(row["sport"], "•")
    delen = [
        f'<div class="tk-kaart{" tk-gedimd" if gedimd else ""}" id="{kaart_id(row["activity_key"])}">',
        f'<div class="tk-icoon" style="background:{_hex_alpha(sportkleur, .18)}">{icoon}</div>',
        f'<div class="tk-datum"><div class="tk-dag">{t.day} {MAANDEN[t.month - 1]}</div>'
        f'<div class="tk-jaar">{t:%H:%M} · {t.year}</div></div>',
    ]
    badge_html = "".join(f'<span class="tk-badge">{html.escape(b)}</span>'
                         for b in (badges or []))
    notitie = row.get("user_note")
    notitie_html = ""
    if isinstance(notitie, str) and notitie.strip():
        notitie_html = (f'<div class="tk-notitie" title="{html.escape(notitie)}">'
                        f'“{html.escape(notitie.strip())}”</div>')
    delen.append(
        f'<div><div class="tk-titel">{html.escape(sessie_titel(row))}</div>'
        f'<div class="tk-sub">{html.escape(sessie_subtitel(row))}{badge_html}</div>'
        f'{notitie_html}</div>')

    cellen = []
    for stat, pos in zip(stats, posities):
        if pos is None:
            meter = ""
        else:
            breedte = max(6, round(pos.p * 100))
            meter = (f'<div class="tk-meter" title="{html.escape(positie_tekst(row, stat, pos))}">'
                     f'<span style="width:{breedte}%;background:{kleur(pos.p)}"></span></div>')
        cellen.append(
            f'<div><div class="tk-waarde">{html.escape(stat.tekst)}</div>{meter}'
            f'<div class="tk-label">{html.escape(stat.label)}</div></div>')
    delen.append(f'<div class="tk-stats">{"".join(cellen)}</div></div>')
    return "".join(delen)


def filter_sessies(acts: pd.DataFrame, filter_naam: str, zoek: str = "") -> pd.DataFrame:
    """Sessies voor het overzicht: sportfilter + vrije zoekterm, nieuwste eerst."""
    keuze = FILTERS.get(filter_naam)
    df = acts
    if keuze == "overig":
        df = df[~df["sport"].isin(_TRIATLON)]
    elif keuze:
        df = df[df["sport"].isin(keuze)]
    zoek = (zoek or "").strip().lower()
    if zoek:
        def past(r) -> bool:
            t = r["start_time"]
            hooi = " ".join([
                sessie_titel(r), sessie_subtitel(r), str(r.get("Sport") or ""),
                str(r.get("user_note") or ""), str(r.get("training_label") or ""),
                f"{t:%d-%m-%Y} {t.day} {MAANDEN[t.month - 1]}",
                "transport" if is_transport(r) else "",
            ]).lower()
            return all(w in hooi for w in zoek.split())
        df = df[df.apply(past, axis=1)] if not df.empty else df
    return df.sort_values("start_time", ascending=False)


__all__ = [
    "FILTERS", "GEEN_WAARDE", "KAART_CSS", "PER_PAGINA", "Positie", "SPORT_ICOON",
    "Stat", "VERGELIJK_DAGEN", "filter_sessies", "kaart_html", "kaart_id",
    "kaart_stats", "kleur", "positie", "referentie_masker", "sessie_subtitel",
    "sessie_titel", "stat_waarden",
]
