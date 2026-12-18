"""Verouderde streak-/freezelogica — alleen nog voor de historie in de export.

Sinds 05-10-2026 (exportschema 3) toont de app geen streak meer; de
core-weekteller (:mod:`tricoach.weekcount`) vervangt hem. :mod:`tricoach.export`
gebruikt deze functies nog om de verouderde kolommen ``is_day_complete``,
``is_full_day``, ``freeze_used`` en ``streak_on_date`` van ``core_daily`` te
vullen voor dagen t/m ``export.LEGACY_STREAK_UNTIL``. Niet gebruiken voor
nieuwe functionaliteit.

**Kernkeuze toen, bevestigd door de atleet:** een streak freeze houdt de reeks
intact (de teller springt niet terug naar 0) maar telt zelf niet mee in het
getal — het streakgetal blijft het aantal dagen dat je *echt* iets deed.
"""
from __future__ import annotations

from datetime import date, timedelta

DEFAULT_THRESHOLD = 1
FULL_DAY_THRESHOLD = 6
MAX_FREEZES_PER_MONTH = 2


def is_dag_compleet(counts: dict[date, int], day: date, threshold: int = DEFAULT_THRESHOLD) -> bool:
    """Is deze dag compleet? (aantal gelogde oefeningen >= drempel)."""
    return counts.get(day, 0) >= threshold


def is_volledige_dag(counts: dict[date, int], day: date) -> bool:
    """Puur cosmetische vlag: >= 6 oefeningen op deze dag."""
    return counts.get(day, 0) >= FULL_DAY_THRESHOLD


def compute_freezes(complete_days: set[date], today: date) -> set[date]:
    """Welke dagen worden door een streak freeze gered?

    Vooruitlopend, chronologisch, deterministisch: van de vroegste dag in
    ``complete_days`` tot en met ``today``. Een dag ``d`` krijgt een freeze
    precies als:

    1. ``d`` zelf NIET compleet is — er valt iets te redden.
    2. de dag ervóór WEL compleet is. Dit implementeert "nooit twee dagen
       achter elkaar redden" vanzelf: een bevroren dag zit per definitie
       niet in ``complete_days``, dus een bevroren ``d-1`` diskwalificeert
       ``d`` automatisch (conditie 2 faalt dan voor ``d``).
    3. de dag erná WEL compleet is — "precies één dag ontbreekt tussen twee
       complete dagen". Hierdoor kan ``today`` zelf nooit bevroren worden
       (er is nog geen "dag erna" om aan te toetsen), wat correct is:
       vandaag is nog niet gemist, het is nog bezig.
    4. de maandquota (:data:`MAX_FREEZES_PER_MONTH`) voor die kalendermaand
       nog niet op is. Omdat de doorloop chronologisch is, krijgen de
       vroegste gaten in een maand de freeze.
    """
    if not complete_days:
        return set()
    start = min(complete_days)
    bevroren: set[date] = set()
    gebruikt: dict[tuple[int, int], int] = {}
    d = start
    while d <= today:
        if d not in complete_days:
            vorige_compleet = (d - timedelta(days=1)) in complete_days
            volgende_compleet = (d + timedelta(days=1)) in complete_days
            maand = (d.year, d.month)
            if (vorige_compleet and volgende_compleet
                    and gebruikt.get(maand, 0) < MAX_FREEZES_PER_MONTH):
                bevroren.add(d)
                gebruikt[maand] = gebruikt.get(maand, 0) + 1
        d += timedelta(days=1)
    return bevroren


def current_streak(complete_days: set[date], freezes: set[date], today: date) -> int:
    """De actuele streak (in echt-gelogde dagen; freezes tellen niet mee).

    Ankerpunt: ``today`` als die compleet is, anders ``today - 1 dag`` (zo
    lijkt de streak overdag niet nul, terwijl je de dag nog niet hebt
    afgesloten). Loopt daarna achteruit zolang een dag compleet of bevroren
    is; een bevroren dag overbrugt zonder zelf de teller te verhogen.
    """
    anker = today if today in complete_days else today - timedelta(days=1)
    streak = 0
    d = anker
    while d in complete_days or d in freezes:
        if d in complete_days:
            streak += 1
        d -= timedelta(days=1)
    return streak
