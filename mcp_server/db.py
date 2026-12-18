"""Read-only toegang tot de trainingsdatabase van de coach-app.

De app (en de Garmin-sync) schrijven in rollback-journal-modus (geen WAL —
WAL leunt op gedeeld geheugen, en dat is op sommige bestandssystemen (FUSE, netwerkshares) riskant).
Deze server opent de database daarom met:

- ``mode=ro`` (URI): SQLite weigert elke schrijfactie;
- ``PRAGMA query_only``: tweede slot op de deur;
- een busy-timeout plus een paar herhalingen: tijdens een sync-commit houdt
  de schrijver kort een exclusieve lock, en dan wachten we gewoon even.

De container hangt ``data/`` bovendien read-only in, dus ook buiten SQLite om
kan er niets worden gewijzigd. Hergebruik van ``tricoach.storage.connect`` is
hier bewust uitgesloten: die maakt tabellen aan en draait migraties.
"""

import sqlite3
import time
from contextlib import contextmanager

from mcp_server import settings


def _open() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{settings.DB_PATH}?mode=ro", uri=True,
                           timeout=10.0, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


@contextmanager
def readonly():
    """Een verse read-only verbinding per tool-aanroep (goedkoop, geen gedeelde
    toestand tussen threads)."""
    laatste = None
    for poging in range(4):
        try:
            conn = _open()
            break
        except sqlite3.OperationalError as e:  # bijv. hot journal tijdens een commit
            laatste = e
            time.sleep(0.5 * (poging + 1))
    else:
        raise RuntimeError(f"database tijdelijk niet leesbaar: {laatste}")
    try:
        yield conn
    finally:
        conn.close()


def query(conn: sqlite3.Connection, sql: str, params=()) -> list[tuple]:
    """SELECT met een paar herhalingen bij 'database is locked'."""
    for poging in range(4):
        try:
            return conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) and "busy" not in str(e) or poging == 3:
                raise
            time.sleep(0.5 * (poging + 1))
    return []
