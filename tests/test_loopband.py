"""Loopband (indoor lopen) en de sessiekaarten — tests.

Draai met: python tests/test_loopband.py

Een loopbandrun telt mee voor volume, belasting, zones en loopdynamiek, maar
niet in tempo-vergelijkingen met buiten (horloge-schatting van de snelheid).
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tricoach import sessielijst as sl  # noqa: E402
from tricoach.analysis import aerobic_efficiency_trend  # noqa: E402
from tricoach.formatting import sessie_tempo, sport_label  # noqa: E402
from tricoach.power import (  # noqa: E402
    BINNEN, is_indoor, is_treadmill, outdoor_pace_sessions, pace_environment,
)
from tricoach.progress import efficiency_factor, race_prediction  # noqa: E402

TZ = "Europe/Amsterdam"


def _acts(rijen: list[dict]) -> pd.DataFrame:
    basis = {"sub_sport": "generic", "is_indoor": np.nan, "avg_hr": 140.0,
             "max_hr": 160.0, "total_ascent": 20.0, "calories": 400.0,
             "avg_power": np.nan, "excluded_reason": None, "active_s": np.nan,
             "z1_s": 0, "z2_s": 1800, "z3_s": 0, "z4_s": 0, "z5_s": 0,
             "aerobic_efficiency": 1.0, "user_note": None, "training_label": None,
             "pool_length": np.nan}
    df = pd.DataFrame([{**basis, **r} for r in rijen])
    df["start_time"] = pd.to_datetime(df["start_time"]).dt.tz_localize(TZ)
    df["avg_speed_ms"] = df["distance_m"] / df["duration_s"]
    df["Sport"] = df["sport"].map(sport_label)
    return df


def test_herkenning() -> None:
    assert is_indoor("treadmill") and is_indoor("indoor_running")
    assert is_indoor("virtual_activity") and not is_indoor("generic")
    assert not is_indoor(None)
    assert is_treadmill({"sport": "running", "is_indoor": 1})
    assert not is_treadmill({"sport": "running", "is_indoor": np.nan})
    assert not is_treadmill({"sport": "cycling", "is_indoor": 1})
    print("1. treadmill/indoor_running = indoor; loopband = lopen + indoor: OK")


def _set() -> pd.DataFrame:
    return _acts([
        {"activity_key": "b1", "sport": "running", "start_time": "2026-11-01 08:00",
         "distance_m": 10000.0, "duration_s": 3600.0},
        {"activity_key": "b2", "sport": "running", "start_time": "2026-11-05 08:00",
         "distance_m": 8000.0, "duration_s": 2900.0},
        # Loopband: veel te snel volgens het horloge.
        {"activity_key": "lb", "sport": "running", "start_time": "2026-11-08 08:00",
         "distance_m": 10000.0, "duration_s": 2400.0, "is_indoor": 1,
         "sub_sport": "treadmill", "total_ascent": np.nan},
        {"activity_key": "fi", "sport": "cycling", "start_time": "2026-11-09 08:00",
         "distance_m": 40000.0, "duration_s": 4800.0, "is_indoor": 1,
         "sub_sport": "virtual_activity"},
    ])


def test_tempo_analyses() -> None:
    acts = _set()
    buiten = outdoor_pace_sessions(acts)
    assert set(buiten["activity_key"]) == {"b1", "b2"}, "binnen (loopband én virtueel) eruit"
    assert set(pace_environment(acts, BINNEN)["activity_key"]) == {"lb", "fi"}
    assert "lb" not in set(efficiency_factor(acts)["start_time"].map(
        lambda t: acts.loc[acts["start_time"] == t, "activity_key"].iloc[0]))
    pred = race_prediction(None, acts, {"swim_m": 1500, "bike_m": 40000, "run_m": 10000})
    # Beste buitenloop is b1 (10 km in 3600 s), niet de 'snelle' loopband (2400 s).
    assert abs(pred["loop"] - 3600) < 1, pred["loop"]
    assert pred["fiets"] is None, "virtuele snelheid voorspelt geen racetijd"
    trend = aerobic_efficiency_trend(acts)
    # Eerste binnensessie: geen pijl t.o.v. buiten.
    assert trend["lb"]["delta_pct"] is None and trend["lb"]["note"] == "geen eerdere sessie"
    assert trend["b2"]["ref"] == acts.loc[acts["activity_key"] == "b1", "start_time"].iloc[0]
    print("2. binnen apart van EF, racevoorspelling en efficiëntietrend: OK")


def test_kaarten() -> None:
    acts = _set()
    w = sl.stat_waarden(acts)
    lb = acts.set_index("activity_key").loc["lb"].copy()
    lb["activity_key"] = "lb"
    assert sl.sessie_subtitel(lb) == "Loopband"
    labels = [s.label for s in sl.kaart_stats(lb, w.loc["lb"])]
    assert "Stijging" not in labels, labels
    buiten = acts.set_index("activity_key").loc["b2"].copy()
    buiten["activity_key"] = "b2"
    assert sl.sessie_subtitel(buiten) == "Hardlopen"
    # NaN in is_indoor mag een buitenloop niet tot 'binnen' maken.
    assert "Stijging" in [s.label for s in sl.kaart_stats(buiten, w.loc["b2"])]
    assert sl.sessie_titel(buiten) == "Ochtendloop"
    assert sessie_tempo("walking", 3000, 3000) == "16:40/km"
    print("3. kaart: loopband zonder stijging, buitenloop mét (NaN-veilig): OK")


def test_vergelijking() -> None:
    rijen = [{"activity_key": f"r{i}", "sport": "running",
              "start_time": f"2026-11-{i + 1:02d} 08:00",
              "distance_m": 5000.0 + 1000 * i, "duration_s": 1800.0 + 300 * i}
             for i in range(6)]
    rijen.append({"activity_key": "lb", "sport": "running",
                  "start_time": "2026-11-10 08:00", "distance_m": 20000.0,
                  "duration_s": 3600.0, "is_indoor": 1, "sub_sport": "treadmill"})
    rijen.append({"activity_key": "nu", "sport": "running",
                  "start_time": "2026-11-12 08:00", "distance_m": 12000.0,
                  "duration_s": 4000.0})
    acts = _acts(rijen)
    w, telt = sl.stat_waarden(acts), sl.referentie_masker(acts)
    nu = acts.iloc[-1]
    afstand = sl.positie(acts, w, telt, nu, "afstand")
    assert afstand.n == 7 and afstand.n_lager == 6, afstand  # loopband telt mee
    tempo = sl.positie(acts, w, telt, nu, "snelheid")
    assert tempo.n == 6, tempo  # maar niet in de tempovergelijking
    assert sl.kleur(0) == "#1baf7a" and sl.kleur(1) == "#eb6834"
    print("4. vergelijking: loopband telt mee voor afstand, niet voor tempo: OK")


def main() -> None:
    test_herkenning()
    test_tempo_analyses()
    test_kaarten()
    test_vergelijking()
    print("\nAlle controles geslaagd.")


if __name__ == "__main__":
    main()
