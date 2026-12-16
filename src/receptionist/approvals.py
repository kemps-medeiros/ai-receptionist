"""Requests that wait for staff, and what happens when staff decide.

An approved request runs the same tool with the stored input. The gate is not asked again and the
model takes no part, so what runs is exactly what staff saw.

The customer hears about the decision in the conversation that is open, through the bus, or from the
note on their record the next time they get in touch.
"""

import json
import sqlite3

from receptionist import audit
from receptionist.clock import Clock
from receptionist.events import bus
from receptionist.policy import Policy


class NotPending(Exception):
    """There is no such request, or staff already decided on it."""


def create(conn: sqlite3.Connection, *, session_id: int, tool: str, input: dict, rule: str, reason: str) -> None:
    """Store the exact input. Does not commit: audit.record saves the request with its log row."""
    conn.execute(
        "INSERT INTO approvals (session_id, tool, input, rule, reason) VALUES (?, ?, ?, ?, ?)",
        (session_id, tool, json.dumps(input, ensure_ascii=False), rule, reason),
    )


def pending(conn: sqlite3.Connection, clock: Clock, limits: Policy) -> list[dict]:
    """The requests that staff have to decide on, oldest first, with the exact call that would run."""
    from receptionist import tools  # Here because tools imports this module to create requests.

    requests = []
    for row in conn.execute("SELECT * FROM approvals WHERE status = 'pending' ORDER BY id").fetchall():
        ctx = tools.Context.for_session(conn, clock, limits, row["session_id"])
        customer = ctx.crm.get(ctx.customer_phone)
        input = json.loads(row["input"])
        requests.append(
            {
                "id": row["id"],
                "rule": row["rule"],
                "reason": row["reason"],
                "customer": {"name": customer and customer["name"], "phone": ctx.customer_phone},
                "summary": tools.parse(row["tool"], input).summary(ctx),
                "tool": row["tool"],
                "input": input,
            }
        )
    return requests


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
    from receptionist import tools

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
    verdict = "approved" if decision == "approved" else "did not approve"
    message = f"A member of staff {verdict} your request to {summary}. {outcome}"
    bus.publish(
        {
            "type": "decision",
            "phone": ctx.customer_phone,
            "approval_id": approval_id,
            "decision": decision,
            "tool": request["tool"],
            "input": input,
            "result": result,
            "message": message,
        }
    )
    return result
