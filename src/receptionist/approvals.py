"""Requests that wait for staff, and what happens when staff decide.

An approved request runs the same tool with the stored input. The gate is not asked again and the
model takes no part, so what runs is exactly what staff saw.
"""

import json
import sqlite3

from receptionist import audit
from receptionist.clock import Clock
from receptionist.policy import Policy


class NotPending(Exception):
    """There is no such request, or staff already decided on it."""


def create(conn: sqlite3.Connection, *, session_id: int, tool: str, input: dict, rule: str, reason: str) -> None:
    """Store the exact input. Does not commit: audit.record saves the request with its log row."""
    conn.execute(
        "INSERT INTO approvals (session_id, tool, input, rule, reason) VALUES (?, ?, ?, ?, ?)",
        (session_id, tool, json.dumps(input, ensure_ascii=False), rule, reason),
    )


def approve(conn: sqlite3.Connection, clock: Clock, limits: Policy, approval_id: int, staff: str) -> dict:
    """Run the stored request and return its result.

    If it is no longer possible, such as a time taken since then, the request stays approved and the
    result has status "failed", in the log too.
    """
    return _decide(conn, clock, limits, approval_id, staff, "approved")


def reject(conn: sqlite3.Connection, clock: Clock, limits: Policy, approval_id: int, staff: str) -> dict:
    return _decide(conn, clock, limits, approval_id, staff, "rejected")


def _decide(
    conn: sqlite3.Connection, clock: Clock, limits: Policy, approval_id: int, staff: str, decision: str
) -> dict:
    from receptionist import tools  # Here because tools imports this module to create requests.

    try:
        # Changing the status first locks the database, so two clicks cannot run a request twice.
        claimed = conn.execute(
            "UPDATE approvals SET status = ?, decided_by = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
            (decision, staff, clock.now().isoformat(), approval_id),
        )
        if claimed.rowcount == 0:
            raise NotPending(f"request {approval_id} is not pending")
        request = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        input = json.loads(request["input"])
        ctx = tools.Context.for_session(conn, clock, limits, request["session_id"])
        tool = tools.parse(request["tool"], input)
        summary = tool.summary(ctx)  # Before it runs, while the visit still has its old time.

        if decision == "rejected":
            result = {"status": "rejected", "executed": False}
            outcome = "Nothing changed."
        else:
            try:
                result = tool.run(ctx)
                outcome = "It is done."
            except tools.ToolError as error:
                result = {"status": "failed", "executed": False, "reason": str(error)}
                outcome = "It was no longer possible, so nothing changed."
        ctx.crm.add_note(ctx.customer_phone, f"Staff {decision} this request: {summary}. {outcome} Tell the customer.")

        audit.record(
            conn,
            clock,
            session_id=request["session_id"],
            tool=request["tool"],
            input=input,
            decision=decision,
            rule=request["rule"],
            result=result,
            actor=f"staff:{staff}",
        )
    except Exception:
        conn.rollback()
        raise
    return result
