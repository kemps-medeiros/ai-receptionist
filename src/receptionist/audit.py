"""The audit log: one row in `audit_log` and the same row as a line in audit.jsonl.

The file sits next to the database, so data/receptionist.db writes to data/audit.jsonl and a
temporary database never touches it. It is append-only: `receptionist seed` does not clear it.
"""

import json
import sqlite3
from pathlib import Path

from receptionist.clock import Clock
from receptionist.events import bus


def record(
    conn: sqlite3.Connection,
    clock: Clock,
    *,
    session_id: int | None,
    tool: str,
    input: dict,
    decision: str,
    actor: str,
    rule: str | None = None,
    result: dict | None = None,
) -> None:
    """Log one tool call (actor "agent") or one staff decision (actor "staff:<name>").

    Commits the connection, so changes the tool left uncommitted are saved together with their
    log row. If either destination fails, the row and those changes are rolled back. Once saved, the
    row goes to the open pages.
    """
    row = {
        "ts": clock.now().isoformat(),
        "session_id": session_id,
        "tool": tool,
        "input": input,
        "decision": decision,
        "rule": rule,
        "result": result,
        "actor": actor,
    }
    with conn:
        row_id = conn.execute(
            "INSERT INTO audit_log (ts, session_id, tool, input, decision, rule, result, actor)"
            " VALUES (:ts, :session_id, :tool, :input, :decision, :rule, :result, :actor)",
            {**row, "input": _json(input), "result": None if result is None else _json(result)},
        ).lastrowid
        with _jsonl_path(conn).open("a", encoding="utf-8") as file:
            file.write(_json({"id": row_id, **row}) + "\n")
    bus.publish({"type": "audit", "entry": {"id": row_id, **row}})


def latest(conn: sqlite3.Connection, limit: int) -> list[dict]:
    """The last rows, newest first, with the customer that each session belongs to."""
    rows = conn.execute(
        "SELECT audit_log.*, sessions.customer_phone, customers.name AS customer_name FROM audit_log"
        " LEFT JOIN sessions ON sessions.id = audit_log.session_id"
        " LEFT JOIN customers ON customers.phone = sessions.customer_phone"
        " ORDER BY audit_log.id DESC LIMIT ?",
        (limit,),
    )
    return [
        {**dict(row), "input": json.loads(row["input"]), "result": row["result"] and json.loads(row["result"])}
        for row in rows
    ]


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False)


def _jsonl_path(conn: sqlite3.Connection) -> Path:
    database = conn.execute("PRAGMA database_list").fetchone()["file"]
    if not database:
        raise ValueError("the audit log needs a database on disk, not in memory")
    return Path(database).with_name("audit.jsonl")
