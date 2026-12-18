"""Weekteller voor de core-/mobiliteitsroutine (vervangt de streak, 05-10-2026).

Waarom geen streak: een streak beloont het minimum en voelt nep als één
stretch de dag redt. De weekteller laat zien hoeveel *echte* dagen je per
week deed. Een gemiste dag heeft geen gevolgen: niets reset, niets gaat
"verloren".

Definities (drempel en doel instelbaar via ``core`` in config.yaml):

- **echte dag**: minstens ``real_day_threshold`` (5) oefeningen op die
  kalenderdag (lokale tijd, Europe/Amsterdam — ``core_log.log_date``);
- **deeldag**: 1 t/m drempel-1 oefeningen; zichtbaar, telt niet voor het doel;
- **week**: ISO-week, maandag t/m zondag; label ``'2026-W41'``, hetzelfde
  formaat als :func:`tricoach.strength.rules.iso_week_label`;
- **weekdoel**: ``week_goal`` (4) echte dagen.

Puur: werkt op ``dict[date, int]`` (oefeningen per dag), geen ``sqlite3``.
"""

from __future__ import annotations

from datetime import date, timedelta

DEFAULT_REAL_DAY_THRESHOLD = 5
DEFAULT_WEEK_GOAL = 4

LEEG, DEELDAG, ECHTE_DAG = 0, 1, 2


def settings(config: dict | None) -> tuple[int, int]:
    """``(real_day_threshold, week_goal)`` uit config.yaml, met defaults."""
    core = (config or {}).get("core") or {}

    def _int(sleutel, standaard):
        try:
            return max(1, int(core.get(sleutel, standaard)))
        except (TypeError, ValueError):
            return standaard
    return (_int("real_day_threshold", DEFAULT_REAL_DAY_THRESHOLD),
            _int("week_goal", DEFAULT_WEEK_GOAL))


def day_level(n: int, threshold: int = DEFAULT_REAL_DAY_THRESHOLD) -> int:
    """0 = leeg, 1 = deeldag, 2 = echte dag."""
    if n >= threshold:
        return ECHTE_DAG
    return DEELDAG if n > 0 else LEEG


def is_real_day(n: int, threshold: int = DEFAULT_REAL_DAY_THRESHOLD) -> bool:
    return day_level(n, threshold) == ECHTE_DAG


def is_partial_day(n: int, threshold: int = DEFAULT_REAL_DAY_THRESHOLD) -> bool:
    return day_level(n, threshold) == DEELDAG


def week_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def iso_week(d: date) -> str:
    jaar, week, _ = d.isocalendar()
    return f"{jaar}-W{week:02d}"


def real_days_in_week_to_date(counts: dict[date, int], d: date,
                              threshold: int = DEFAULT_REAL_DAY_THRESHOLD) -> int:
    """Echte dagen van maandag van de week van ``d`` tot en met ``d``."""
    maandag = week_monday(d)
    return sum(1 for i in range((d - maandag).days + 1)
               if is_real_day(counts.get(maandag + timedelta(days=i), 0), threshold))


def weeks(counts: dict[date, int], today: date, n_weeks: int = 8,
          threshold: int = DEFAULT_REAL_DAY_THRESHOLD) -> list[dict]:
    """De laatste ``n_weeks`` ISO-weken t/m de lopende, oudste eerst:
    ``{"week", "monday", "real_days", "partial_days"}``. De lopende week telt
    t/m ``today`` (dagen in de toekomst bestaan nog niet)."""
    uit = []
    huidige_maandag = week_monday(today)
    for k in range(n_weeks - 1, -1, -1):
        maandag = huidige_maandag - timedelta(weeks=k)
        niveaus = [day_level(counts.get(maandag + timedelta(days=i), 0), threshold)
                   for i in range(7) if maandag + timedelta(days=i) <= today]
        uit.append({"week": iso_week(maandag), "monday": maandag,
                    "real_days": niveaus.count(ECHTE_DAG),
                    "partial_days": niveaus.count(DEELDAG)})
    return uit


def heatmap_matrix(counts: dict[date, int], start: date, end: date,
                   threshold: int = DEFAULT_REAL_DAY_THRESHOLD) -> tuple[list, list, list, list]:
    """``(z, x_labels, y_labels, hovertext)`` voor een 7-rijen (ma..zo) x
    N-weken kalenderheatmap. ``z``: 0 = leeg, 1 = deeldag, 2 = echte dag;
    ``None`` buiten ``[start, end]``. Kolomlabels zijn ISO-weken."""
    start_maandag = week_monday(start)
    n_weken = (week_monday(end) - start_maandag).days // 7 + 1
    z = [[None] * n_weken for _ in range(7)]
    hover = [[""] * n_weken for _ in range(7)]
    x_labels = []
    for w in range(n_weken):
        maandag = start_maandag + timedelta(weeks=w)
        x_labels.append(iso_week(maandag))
        for i in range(7):
            d = maandag + timedelta(days=i)
            if start <= d <= end:
                n = counts.get(d, 0)
                z[i][w] = day_level(n, threshold)
                hover[i][w] = f"{d:%d-%m-%Y}: {n} oefening{'en' if n != 1 else ''}"
    return z, x_labels, ["ma", "di", "wo", "do", "vr", "za", "zo"], hover
