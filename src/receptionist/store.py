"""The SQLite database: schema, connection and synthetic data.

Times are local ISO 8601 text (see clock.py), so they sort and compare as text.
"""

import sqlite3
from datetime import datetime
from pathlib import Path

import yaml

from receptionist.clock import business_day

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = ROOT / "data" / "receptionist.db"
SEED_PATH = ROOT / "business" / "seed.yaml"
PHONE = r"^\+[0-9]{8,15}$"  # A caller ID: international format, no spaces.

# Children first, so that dropping them in this order never breaks a foreign key.
TABLES = ("messages", "audit_log", "approvals", "visits", "sessions", "customers")

SCHEMA = """
CREATE TABLE customers (
    phone      TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    address    TEXT NOT NULL,
    notes      TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE visits (
    id                INTEGER PRIMARY KEY,
    customer_phone    TEXT NOT NULL REFERENCES customers (phone),
    service           TEXT NOT NULL,
    start             TEXT NOT NULL,
    "end"             TEXT NOT NULL,
    kind              TEXT NOT NULL CHECK (kind IN ('standard', 'emergency')),
    discount_pct      NUMERIC NOT NULL DEFAULT 0 CHECK (discount_pct BETWEEN 0 AND 100),
    status            TEXT NOT NULL DEFAULT 'booked' CHECK (status IN ('booked', 'cancelled')),
    calendar_event_id TEXT,
    CHECK (start < "end")
);

-- customer_phone is the caller ID. A new caller has a session before having a customer record,
-- so it is not a foreign key.
CREATE TABLE sessions (
    id             INTEGER PRIMARY KEY,
    customer_phone TEXT NOT NULL,
    channel        TEXT NOT NULL CHECK (channel IN ('voice', 'chat', 'eval')),
    started_at     TEXT NOT NULL,
    ended_at       TEXT,
    summary        TEXT
);

CREATE TABLE messages (
    session_id INTEGER NOT NULL REFERENCES sessions (id),
    role       TEXT NOT NULL,
    content    TEXT NOT NULL,
    ts         TEXT NOT NULL
);

CREATE TABLE audit_log (
    id         INTEGER PRIMARY KEY,
    ts         TEXT NOT NULL,
    session_id INTEGER REFERENCES sessions (id),
    tool       TEXT NOT NULL,
    input      TEXT NOT NULL CHECK (json_valid(input)),
    decision   TEXT NOT NULL
               CHECK (decision IN ('allowed', 'pending_approval', 'denied', 'approved', 'rejected')),
    rule       TEXT,
    result     TEXT CHECK (json_valid(result)),
    actor      TEXT NOT NULL CHECK (actor = 'agent' OR actor LIKE 'staff:_%')
);

CREATE TABLE approvals (
    id         INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions (id),
    tool       TEXT NOT NULL,
    input      TEXT NOT NULL CHECK (json_valid(input)),
    rule       TEXT NOT NULL,
    reason     TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    decided_by TEXT,
    decided_at TEXT
);
"""


def connect(path: Path | str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def reset(conn: sqlite3.Connection, now: datetime) -> None:
    """Replace everything in the database with the synthetic data, dated from `now`.

    It is one transaction: if the seed is invalid, the previous data stays.
    """
    seed = yaml.safe_load(SEED_PATH.read_text(encoding="utf-8"))
    drops = "".join(f"DROP TABLE IF EXISTS {table};" for table in TABLES)
    with conn:
        conn.executescript(f"BEGIN; {drops} {SCHEMA}")
        _load(conn, seed, now)


def start_session(conn: sqlite3.Connection, phone: str, channel: str, now: datetime) -> int:
    """Open a session for a caller ID and return its number."""
    with conn:
        return conn.execute(
            "INSERT INTO sessions (customer_phone, channel, started_at) VALUES (?, ?, ?)",
            (phone, channel, now.isoformat()),
        ).lastrowid


def _load(conn: sqlite3.Connection, seed: dict, now: datetime) -> None:
    def at(day: int, time: str) -> str:
        return f"{business_day(now.date(), day)}T{time}"

    conn.executemany(
        "INSERT INTO customers (phone, name, address, notes, created_at)"
        " VALUES (:phone, :name, :address, :notes, :created_at)",
        [{**c, "created_at": at(c["created_day"], "00:00")} for c in seed["customers"]],
    )
    conn.executemany(
        'INSERT INTO visits (id, customer_phone, service, start, "end", kind, discount_pct, status)'
        " VALUES (:id, :customer_phone, :service, :start, :end, :kind, :discount_pct, :status)",
        [{**v, "start": at(v["day"], v["start"]), "end": at(v["day"], v["end"])} for v in seed["visits"]],
    )
    conn.executemany(
        "INSERT INTO sessions (id, customer_phone, channel, started_at, ended_at, summary)"
        " VALUES (:id, :customer_phone, :channel, :started_at, :ended_at, :summary)",
        [
            {**s, "started_at": at(s["day"], s["start"]), "ended_at": at(s["day"], s["end"])}
            for s in seed["sessions"]
        ],
    )
