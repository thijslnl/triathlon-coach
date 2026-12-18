"""Pure businesslogica voor krachttraining: geen ``sqlite3``-import.

Vier verantwoordelijkheden, in deze module gebundeld omdat ze allemaal zuiver
zijn (invoer -> uitvoer, geen database, geen Streamlit):

- **Progressie**: Epley-1RM, volume, beste set, persoonlijke records per
  ``load_type`` (weight/bodyweight/time/distance).
- **Rotatie**: welk sjabloon is aan de beurt.
- **Signalen**: een deload-suggestie na 7 weken, en een conflictwaarschuwing
  als een krachtsessie te dicht op een kwaliteitssessie (interval, tempo,
  lange rit) ligt — de reden dat deze module in tricoach zit en niet in een
  losse krachtapp: ze leest de bestaande trainingsdata en zones.
- **Fase-instelling**: welke doelsets/reps gelden (1/2/3), uit config.yaml.

``tricoach/strength/catalog.py`` en ``store.py`` roepen deze functies aan met
data die ze uit SQLite hebben geladen; hier komt geen ``sqlite3`` aan te pas,
zodat deze module zonder database te testen is.
"""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd

from tricoach.formatting import local_time
from tricoach.sportzones import bike_lthr, ftp, run_lthr

# --------------------------------------------------------------------- fase --


def current_phase(config: dict) -> int:
    """De actuele krachtfase (1, 2 of 3) uit config.yaml, geklemd, default 1."""
    try:
        fase = int((config.get("training") or {}).get("phase", 1))
    except (TypeError, ValueError):
        return 1
    return min(max(fase, 1), 3)


def phase_target(item: dict, phase: int) -> tuple[int | None, str | None]:
    """``(target_sets, target_reps)`` voor deze fase uit een sjabloon-item.

    Valt terug op fase 1 als de kolommen voor de gevraagde fase leeg zijn
    (bijv. een net toegevoegd item waarvan nog niet alle fases zijn ingevuld).
    """
    sets = item.get(f"target_sets_p{phase}")
    reps = item.get(f"target_reps_p{phase}")
    if sets is None and reps is None and phase != 1:
        return item.get("target_sets_p1"), item.get("target_reps_p1")
    return sets, reps


def parse_target_reps(text: str | None) -> int | None:
    """Het numerieke deel van een doelnotatie (``"8"``->8, ``"40m"``->40,
    ``"30s"``->30). ``"max"`` (bijv. bij pull-ups) heeft geen doelaantal om
    een beste set tegen af te zetten en geeft ``None``.
    """
    if not text:
        return None
    tekst = str(text).strip().lower()
    if tekst == "max":
        return None
    cijfers = "".join(c for c in tekst if c.isdigit())
    return int(cijfers) if cijfers else None


# ----------------------------------------------------------------- rotatie --


def next_template_id(active_templates: list[dict], last_template_id: int | None) -> int | None:
    """Het sjabloon dat nu aan de beurt is.

    ``active_templates`` moet al gesorteerd zijn op ``sort_order``. Geeft de
    opvolger van ``last_template_id`` met wrap-around naar de eerste; geeft
    de eerste als er nog geen historie is óf als het laatst gebruikte
    sjabloon niet meer in de actieve lijst zit (inmiddels gedeactiveerd).
    ``None`` bij een lege lijst.
    """
    if not active_templates:
        return None
    ids = [t["id"] for t in active_templates]
    if last_template_id not in ids:
        return ids[0]
    idx = ids.index(last_template_id)
    return ids[(idx + 1) % len(ids)]


# ----------------------------------------------------------- opwarmfilter --


def working_sets(sets: pd.DataFrame) -> pd.DataFrame:
    """De sets die meetellen voor volume, 1RM en records: geen opwarmsets.

    Dit is HET filterpunt — elke aggregatiefunctie hieronder roept dit als
    eerste regel aan, zoals :func:`tricoach.storage.training_activities` dat
    is voor transport-ritten. Nergens anders in deze module staat een
    ``is_warmup``-vergelijking.
    """
    if sets.empty or "is_warmup" not in sets:
        return sets
    return sets[sets["is_warmup"] == 0]


# -------------------------------------------------------------------- rondes --


def assign_rounds(sets: pd.DataFrame) -> pd.Series:
    """Het rondenummer per set: het volgnummer binnen (workout, oefening, kant,
    opwarm), op volgorde van ``set_number``.

    Links en rechts van dezelfde ronde krijgen zo hetzelfde nummer, ongeacht
    met welke kant je begint; bij ``side = both`` is het gewoon het volgnummer.
    Opwarmsets hebben hun eigen nummering en schuiven de werksets niet op.
    """
    if sets.empty:
        return pd.Series(index=sets.index, dtype="Int64")
    df = sets.assign(
        _w=sets["workout_id"] if "workout_id" in sets else 0,
        _e=sets["exercise_id"] if "exercise_id" in sets else 0,
        _s=sets["side"].fillna("both") if "side" in sets else "both",
        _o=sets["is_warmup"].fillna(0).astype(int) if "is_warmup" in sets else 0,
        _id=sets["id"] if "id" in sets else range(len(sets)),
    ).sort_values(["set_number", "_id"])
    rondes = df.groupby(["_w", "_e", "_s", "_o"]).cumcount() + 1
    return rondes.reindex(sets.index).astype("Int64")


KANTEN = ("left", "right")


def round_table(sets: pd.DataFrame) -> pd.DataFrame:
    """Eén rij per (oefening, ronde) van de gegeven sets, met ``sides`` (de
    gelogde kanten) en ``complete``.

    Een ronde is compleet als hij een ``both``-set bevat, of links én rechts.
    Een ronde met maar één kant is onvolledig — die blijft wel bestaan (en
    telt mee voor volume, 1RM en records), maar niet als gedane ronde.
    Geeft geen onderscheid tussen werk- en opwarmsets: filter vooraf.
    """
    kolommen = ["exercise_id", "round", "sides", "complete"]
    if sets.empty:
        return pd.DataFrame(columns=kolommen)
    df = sets.assign(
        exercise_id=sets["exercise_id"] if "exercise_id" in sets else 0,
        round=(sets["round"] if "round" in sets and sets["round"].notna().all()
               else assign_rounds(sets)),
        side=sets["side"].fillna("both") if "side" in sets else "both",
    )
    rijen = []
    for (ex, ronde), groep in df.groupby(["exercise_id", "round"], sort=True):
        kanten = set(groep["side"])
        rijen.append({"exercise_id": ex, "round": int(ronde), "sides": kanten,
                      "complete": "both" in kanten or set(KANTEN) <= kanten})
    return pd.DataFrame(rijen, columns=kolommen)


def rounds_done(sets: pd.DataFrame) -> int:
    """Aantal complete werkrondes (= ``n_sets_done``), over alle oefeningen.

    Per kant telt een ronde pas als links én rechts gelogd zijn; bij
    ``side = both`` is elke set een ronde."""
    tabel = round_table(working_sets(sets))
    return int(tabel["complete"].sum()) if not tabel.empty else 0


def rounds_incomplete(sets: pd.DataFrame) -> int:
    """Aantal werkrondes met maar één kant (= ``n_rounds_incomplete``)."""
    tabel = round_table(working_sets(sets))
    return int((~tabel["complete"].astype(bool)).sum()) if not tabel.empty else 0


def exercise_done(sets: pd.DataFrame, target_sets: int | None, closed: bool = False) -> bool:
    """Is deze oefening klaar, zodat de app doorgaat naar de volgende?

    Alleen als alle doelrondes compleet zijn en er geen kant meer open staat
    (na de eerste kant van de laatste ronde dus nog níet), of als je hem
    bewust hebt afgerond met een onvolledige ronde (``closed``)."""
    if closed:
        return True
    return (target_sets is not None and rounds_done(sets) >= target_sets
            and rounds_incomplete(sets) == 0)


def next_side(sets: pd.DataFrame) -> str | None:
    """De kant die nu aan de beurt is bij een per-kant-oefening.

    ``sets`` zijn de sets van één oefening van één soort (werk óf opwarm).
    Leeg -> ``None``: de eerste kant kies je zelf. Staat er een ronde open,
    dan de andere kant; anders begint de volgende ronde met de startkant van
    de eerste ronde (R-L, R-L, ... of L-R, L-R, ...).
    """
    per_kant = sets[sets["side"].isin(KANTEN)] if not sets.empty else sets
    if per_kant.empty:
        return None
    volgorde = per_kant.sort_values(["set_number"] + (["id"] if "id" in per_kant else []))
    start = volgorde.iloc[0]["side"]
    tabel = round_table(volgorde)
    open_rondes = tabel[~tabel["complete"].astype(bool)]
    if open_rondes.empty:
        return start
    gelogd = next(iter(open_rondes.iloc[-1]["sides"]))
    return "left" if gelogd == "right" else "right"


def round_status_text(sets: pd.DataFrame, target_sets: int | None) -> str | None:
    """Stand van een per-kant-oefening, bijv. ``"Ronde 3 van 3: rechts ✓,
    links nog te doen"``. ``None`` als er geen werksets per kant zijn."""
    werk = working_sets(sets)
    werk = werk[werk["side"].isin(KANTEN)] if not werk.empty else werk
    if werk.empty:
        return None
    tabel = round_table(werk)
    doel = f" van {target_sets}" if target_sets else ""
    naam = {"left": "links", "right": "rechts"}
    open_rondes = tabel[~tabel["complete"].astype(bool)]
    if not open_rondes.empty:
        r = open_rondes.iloc[-1]
        gelogd = next(iter(r["sides"]))
        andere = "left" if gelogd == "right" else "right"
        return f"Ronde {r['round']}{doel}: {naam[gelogd]} ✓, {naam[andere]} nog te doen"
    laatste = int(tabel["round"].max())
    if target_sets and laatste >= target_sets:
        return f"Alle {laatste} rondes compleet"
    start = next_side(werk)
    return (f"Ronde {laatste}{doel} compleet — ronde {laatste + 1} begint "
            f"{naam[start]}")


# ------------------------------------------------------------------ belasting --


def total_load(unit_weight_kg: float, unit_count: int, plates_kg: float | None) -> float:
    """Totale belasting van een set: ``unit_count × (unit_weight_kg + plates_kg)``.

    ``plates_kg`` is altijd het schijvengewicht **per stuk**: bij een stang alle
    schijven op de stang samen, bij dumbbells de schijven op één dumbbell.
    """
    return float(unit_count or 1) * (float(unit_weight_kg or 0) + float(plates_kg or 0))


def set_load(sets: pd.DataFrame) -> pd.Series:
    """De belasting per set voor alle berekeningen: ``total_load_kg``, met
    ``weight_kg`` als terugval voor sets van vóór de implements (en voor
    DataFrames zonder de nieuwe kolom)."""
    if "total_load_kg" in sets and "weight_kg" in sets:
        return sets["total_load_kg"].combine_first(sets["weight_kg"])
    if "total_load_kg" in sets:
        return sets["total_load_kg"]
    if "weight_kg" in sets:
        return sets["weight_kg"]
    return pd.Series(index=sets.index, dtype=float)


# --------------------------------------------------------------- progressie --


def epley_1rm(weight_kg: float | None, reps: int | None) -> float | None:
    """Geschat 1RM via Epley: gewicht x (1 + reps/30)."""
    if not weight_kg or not reps or reps <= 0:
        return None
    return float(weight_kg) * (1 + float(reps) / 30)


def workout_1rm(sets: pd.DataFrame) -> float | None:
    """Hoogste geschatte 1RM over de werksets van één workout."""
    werk = working_sets(sets)
    if werk.empty:
        return None
    last = set_load(werk)
    waarden = [epley_1rm(last[i], r.get("reps")) for i, r in werk.iterrows()]
    waarden = [w for w in waarden if w is not None]
    return max(waarden) if waarden else None


def workout_volume(sets: pd.DataFrame) -> float:
    """Totaal volume (kg) van de werksets: som(reps x gewicht)."""
    werk = working_sets(sets)
    if werk.empty or "reps" not in werk:
        return 0.0
    reps = werk["reps"].fillna(0)
    gewicht = set_load(werk).fillna(0)
    return float((reps * gewicht).sum())


def workout_best_set(sets: pd.DataFrame, target_reps: int | None = None) -> dict | None:
    """De zwaarste werkset die minstens het doelaantal reps haalde.

    Zonder ``target_reps`` gewoon de zwaarste werkset.
    """
    werk = working_sets(sets)
    if werk.empty:
        return None
    kandidaten = werk.assign(_last=set_load(werk)).dropna(subset=["_last"])
    if target_reps:
        kandidaten = kandidaten[kandidaten["reps"].fillna(0) >= target_reps]
    if kandidaten.empty:
        return None
    return kandidaten.loc[kandidaten["_last"].idxmax()].drop("_last").to_dict()


def target_reps_from_snapshot(sets: pd.DataFrame) -> int | None:
    """Het doelaantal herhalingen uit de doel-snapshot van de sets (``None``
    bij "max", een tijd/afstand, of sets van zonder snapshot)."""
    if sets.empty or "target_reps_snapshot" not in sets:
        return None
    for tekst in sets["target_reps_snapshot"].dropna():
        if (reps := parse_target_reps(str(tekst))) is not None:
            return reps
    return None


def workout_best_load(sets: pd.DataFrame, target_reps: int | None = None) -> float | None:
    """Hoogste ``total_load_kg`` van een werkset die het doelaantal reps haalde."""
    beste = workout_best_set(sets, target_reps)
    if beste is None:
        return None
    last = beste.get("total_load_kg")
    return float(last) if pd.notna(last) else beste.get("weight_kg")


def workout_totals(sets: pd.DataFrame, load_type: str, target_reps: int | None = None) -> dict:
    """Dispatcher: de relevante totalen voor dit ``load_type``, over de
    werksets (opwarmsets zijn al uitgefilterd via :func:`working_sets`).

    Zonder ``target_reps`` wordt het doel uit de set-snapshot gehaald."""
    werk = working_sets(sets)
    if target_reps is None:
        target_reps = target_reps_from_snapshot(werk)
    if load_type in ("weight", "bodyweight"):
        totaal = int(werk["reps"].fillna(0).sum()) if not werk.empty and "reps" in werk else 0
        uit = {"total_reps": totaal}
        if load_type == "weight" or (not werk.empty and set_load(werk).fillna(0).gt(0).any()):
            uit |= {
                "e1rm": workout_1rm(sets),
                "volume_kg": workout_volume(sets),
                "best_set": workout_best_set(sets, target_reps),
                "best_load_kg": workout_best_load(sets, target_reps),
            }
        return uit
    if load_type == "time":
        totaal = float(werk["seconds"].fillna(0).sum()) if not werk.empty and "seconds" in werk else 0.0
        return {"total_seconds": totaal}
    if load_type == "distance":
        totaal = float(werk["meters"].fillna(0).sum()) if not werk.empty and "meters" in werk else 0.0
        return {"total_meters": totaal}
    return {}


def progression_series(sets: pd.DataFrame, workouts: pd.DataFrame, load_type: str,
                       target_reps: int | None = None) -> pd.DataFrame:
    """Eén rij per workout met de relevante totalen, voor de voortgangsgrafiek.

    ``is_deload`` gaat mee zodat de UI die punten apart kan markeren.
    """
    if workouts.empty:
        return pd.DataFrame()
    rijen = []
    for _, w in workouts.iterrows():
        # workouts komt uit store.load_workouts(): de primary key heet daar
        # "id" (zoals bij elke andere tabel), niet "workout_id" — dat laatste
        # is alleen de kolomnaam in strength_set die ernaar verwijst.
        workout_id = w["id"]
        eigen = sets[sets["workout_id"] == workout_id] if not sets.empty else sets
        totals = workout_totals(eigen, load_type, target_reps)
        rijen.append({
            "workout_id": workout_id, "started_at": w["started_at"],
            "is_deload": bool(w.get("is_deload", 0)), **totals,
        })
    return pd.DataFrame(rijen).sort_values("started_at").reset_index(drop=True)


# Voortgangsmaten: de eerste is de hoofdmaat (voor de grafiek).
METRIC_LABELS = {
    "e1rm": "Geschat 1RM (kg)", "best_load_kg": "Zwaarste set op doelreps (kg)",
    "volume_kg": "Volume (kg)", "total_reps": "Totaal reps",
    "total_seconds": "Totale tijd", "total_meters": "Totale afstand (m)",
}


def progress_metrics(load_type: str, track_1rm: bool, has_load: bool) -> list[str]:
    """De voortgangsmaten van een oefening, hoofdmaat eerst.

    - ``track_1rm``: geschat 1RM — alleen zinvol waar extern gewicht de
      belasting domineert (deadlift, RDL, hip thrust, Zercher);
    - tijd/afstand: totale tijd of afstand per sessie (plank, carry);
    - met extern gewicht (``has_load``): zwaarste set op het doelaantal reps
      (bijv. Bulgarian split squat met dumbbells);
    - anders: totaal aantal reps per sessie (pull-ups, kuitheffen zonder gewicht).
    """
    if load_type == "time":
        return ["total_seconds"]
    if load_type == "distance":
        return ["total_meters"]
    if track_1rm:
        return ["e1rm", "volume_kg"]
    if has_load:
        return ["best_load_kg", "volume_kg"]
    return ["total_reps"]


def personal_records(series: pd.DataFrame, load_type: str,
                     metrics: list[str] | None = None) -> dict:
    """Persoonlijke records per relevante metriek, met deloads uitgesloten.

    Een deload kan een PR dus nooit verhogen (het is geen serieuze poging)
    of verlagen (het record blijft gewoon op de niet-deload-waarde staan).
    """
    if series.empty:
        return {}
    niet_deload = series[~series["is_deload"]]
    if niet_deload.empty:
        return {}
    metriek_per_type = {
        "weight": ["e1rm", "volume_kg"],
        "bodyweight": ["total_reps"],
        "time": ["total_seconds"],
        "distance": ["total_meters"],
    }
    uit = {}
    for kolom in (metrics if metrics is not None else metriek_per_type.get(load_type, [])):
        if kolom not in niet_deload or niet_deload[kolom].dropna().empty:
            continue
        idx = niet_deload[kolom].idxmax()
        beste = niet_deload.loc[idx]
        uit[kolom] = {"waarde": beste[kolom], "datum": beste["started_at"],
                     "workout_id": beste["workout_id"]}
    return uit


# ------------------------------------------------------------------ deload --

DELOAD_MELDING = ("Zeven weken zonder deload. Overweeg deze week dezelfde "
                  "oefeningen op 60% van het gewicht.")


def suggest_deload(workouts: pd.DataFrame, today: date | None = None,
                   weeks: int = 7, min_workouts: int = 10) -> bool:
    """Is het tijd voor een deload-suggestie?

    ``True`` als er minstens ``min_workouts`` voltooide workouts zijn gelogd
    én er in de afgelopen ``weeks`` weken geen enkele deload-workout was.
    Zwijgt vanzelf weer voor ``weeks`` weken zodra er een deload gelogd
    wordt, want die valt dan zelf binnen het venster.
    """
    if workouts.empty or "completed_at" not in workouts:
        return False
    voltooid = workouts[workouts["completed_at"].notna()]
    if len(voltooid) < min_workouts:
        return False
    vandaag = today or date.today()
    grens = pd.Timestamp(vandaag) - pd.Timedelta(weeks=weeks)
    gestart = pd.to_datetime(voltooid["started_at"])
    recent_deload = voltooid[voltooid["is_deload"].astype(bool) & (gestart >= grens)]
    return recent_deload.empty


# ------------------------------------------------ koppeling met trainingsdata --

QUALITY_MIN_DURATION_S = 7200
QUALITY_HR_FRACTION = 0.90
QUALITY_POWER_FRACTION = 0.85


def is_quality_session(row, athlete: dict) -> bool:
    """Is dit een kwaliteitssessie (interval, tempo, lange duur) die niet
    vlak naast een zware krachtsessie moet liggen?

    Vorm naar :func:`tricoach.transport.suggest_transport`: vroege
    ``return``s, één criterium per regel.

    1. Elke sport: duur > 2 uur.
    2. Hardlopen: gem. HR boven 90% van de loop-LTHR.
    3. Fietsen: vermogen (NP, val terug op gem. vermogen) boven 85% van de
       FTP als die bekend is; anders (FTP onbekend of geen vermogensdata)
       terugval op gem. HR boven 90% van de fiets-LTHR (die heeft altijd een
       waarde, in tegenstelling tot FTP).
    """
    duration_s = row.get("duration_s")
    if duration_s and duration_s > QUALITY_MIN_DURATION_S:
        return True

    sport = row.get("sport")
    avg_hr = row.get("avg_hr")

    if sport == "running":
        return bool(avg_hr and avg_hr > run_lthr(athlete) * QUALITY_HR_FRACTION)

    if sport == "cycling":
        power = row.get("np_power") or row.get("avg_power")
        drempel_ftp = ftp(athlete)
        if power and drempel_ftp:
            return power > drempel_ftp * QUALITY_POWER_FRACTION
        return bool(avg_hr and avg_hr > bike_lthr(athlete) * QUALITY_HR_FRACTION)

    return False


def check_session_conflict(activities: pd.DataFrame, on_day: date, athlete: dict) -> list[dict]:
    """Kwaliteitssessies op de kalenderdag vóór, op, of ná ``on_day``.

    Blokkeert niets — geeft alleen de treffers terug zodat de UI kan
    signaleren. ``activities`` moet al ``training_activities()``-gefilterd
    zijn: een transportrit of wisselsegment is geen kwaliteitssessie.

    Kijkt bewust naar hele kalenderdagen (niet een strikt 24-uursvenster rond
    middernacht) — dat laatste zou een intervalloop van gisterochtend 07:00
    missen. Dit is de letterlijke programmaregel: "geen zware benen op de
    dag vóór of ná" een kwaliteitssessie.
    """
    if activities.empty:
        return []
    dagen = {on_day - timedelta(days=1): "gisteren", on_day: "vandaag",
             on_day + timedelta(days=1): "morgen"}
    uit = []
    for _, row in activities.iterrows():
        start = row.get("start_time")
        if pd.isna(start):
            continue
        dag = local_time(start).date()
        if dag not in dagen:
            continue
        if not is_quality_session(row, athlete):
            continue
        uit.append({
            "activity_key": row.get("activity_key"), "sport": row.get("sport"),
            "start_time": start, "when": dagen[dag],
            "label": f"{row.get('sport')} ({dagen[dag]})",
        })
    return uit


# ------------------------------------------------------------- weekaggregatie --


def iso_week_label(ts: pd.Series) -> pd.Series:
    """ISO-weeklabel (``'2026-W23'``), zelfde formaat als ``analysis.add_week()``.

    Eigen functie omdat krachtworkouts hun tijdstempel ``started_at`` heten,
    niet ``start_time`` — ``add_week()`` verwacht die laatste kolomnaam.
    Levert identieke labels op dezelfde datum, zodat de merge in de
    herstelgrafiek gegarandeerd aansluit.
    """
    tijden = pd.to_datetime(ts)
    iso = tijden.dt.isocalendar()
    return iso["year"].astype(str) + "-W" + iso["week"].astype(str).str.zfill(2)
