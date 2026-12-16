"""A blocked call waits for staff. Approving it runs the stored input and logs who approved it."""

import json
from contextlib import closing
from datetime import datetime

import pytest

from receptionist import approvals, audit, policy, store, tools
from receptionist.clock import Clock
from receptionist.events import bus

NOW = datetime(2027, 4, 5, 13, 0)  # Monday
LATER = Clock(datetime(2027, 4, 5, 15, 30))
CUSTOMER = "+13125550111"
VISIT = 203  # Tuesday, April 6 at 9 AM, so less than 24 hours away
NEW_TIME = "2027-04-13T10:00"
CANCEL = ("change_visit", {"visit_id": VISIT, "action": "cancel"}, "R-01")
RESCHEDULE = ("change_visit", {"visit_id": VISIT, "action": "reschedule", "new_start": NEW_TIME}, "R-01")
BOOK = (
    "book_visit",
    {"service": "Leak repair", "start": NEW_TIME, "kind": "standard", "discount_pct": 15},
    "R-02",
)


@pytest.fixture
def ctx(tmp_path):
    with closing(store.connect(tmp_path / "test.db")) as conn:
        store.reset(conn, NOW)
        session_id = conn.execute(
            "INSERT INTO sessions (customer_phone, channel, started_at) VALUES (?, 'chat', ?)",
            (CUSTOMER, NOW.isoformat()),
        ).lastrowid
        conn.commit()
        yield tools.Context.for_session(conn, Clock(NOW), policy.load(), session_id)


def rows(ctx, table):
    return [dict(row) for row in ctx.conn.execute(f"SELECT * FROM {table}")]


def state(ctx):
    return {table: rows(ctx, table) for table in ("approvals", "visits", "customers", "audit_log")}


def request(ctx, tool, input):
    """The model's call, which the gate turns into a request. Returns the request's number."""
    assert tools.call(ctx, tool, input)["status"] == "pending_approval"
    return rows(ctx, "approvals")[-1]["id"]


def approve(ctx, approval_id):
    return approvals.approve(ctx.conn, LATER, ctx.policy, approval_id, "Dana")


@pytest.mark.parametrize(("tool", "input", "rule"), [CANCEL, RESCHEDULE, BOOK])
def test_a_blocked_call_is_stored_and_does_not_run(ctx, tool, input, rule):
    visits = rows(ctx, "visits")
    result = tools.call(ctx, tool, input)

    assert (result["status"], result["rule"], result["executed"]) == ("pending_approval", rule, False)
    assert rows(ctx, "visits") == visits
    [stored] = rows(ctx, "approvals")
    assert json.loads(stored["input"]) == input
    assert (stored["session_id"], stored["tool"], stored["rule"]) == (ctx.session_id, tool, rule)
    assert (stored["reason"], stored["status"], stored["decided_by"]) == (result["reason"], "pending", None)


@pytest.mark.parametrize(("tool", "input", "rule"), [CANCEL, RESCHEDULE, BOOK])
def test_approving_runs_the_stored_input_and_logs_who_approved(ctx, monkeypatch, tool, input, rule):
    approval_id = request(ctx, tool, input)
    visits = {visit["id"]: visit for visit in rows(ctx, "visits")}
    ran = []
    run = tools.TOOLS[tool].run
    monkeypatch.setattr(tools.TOOLS[tool], "run", lambda self, ctx: ran.append(self) or run(self, ctx))
    monkeypatch.setattr(tools.TOOLS[tool], "decide", lambda *_: pytest.fail("the gate was asked again"))

    result = approve(ctx, approval_id)

    assert ran == [tools.parse(tool, input)]
    changed = [visit for visit in rows(ctx, "visits") if visit != visits.get(visit["id"])]
    assert len(changed) == 1
    expected = {
        "cancel": {**visits[VISIT], "status": "cancelled"},
        "reschedule": {**visits[VISIT], "start": NEW_TIME, "end": "2027-04-13T12:00"},
        None: {
            **changed[0],
            "customer_phone": CUSTOMER,
            "service": "Leak repair",
            "start": NEW_TIME,
            "end": "2027-04-13T12:00",
            "kind": "standard",
            "discount_pct": 15,
            "status": "booked",
        },
    }
    assert changed[0] == expected[input.get("action")]

    log = rows(ctx, "audit_log")[-1]
    assert (log["decision"], log["actor"], log["rule"]) == ("approved", "staff:Dana", rule)
    assert (log["tool"], json.loads(log["input"]), json.loads(log["result"])) == (tool, input, result)
    assert (log["session_id"], log["ts"]) == (ctx.session_id, "2027-04-05T15:30:00")
    [stored] = rows(ctx, "approvals")
    assert (stored["status"], stored["decided_by"], stored["decided_at"]) == ("approved", "Dana", log["ts"])


def test_the_customer_record_gets_a_note(ctx):
    before = ctx.crm.get(CUSTOMER)["notes"]
    approve(ctx, request(ctx, *RESCHEDULE[:2]))
    assert ctx.crm.get(CUSTOMER)["notes"] == before + (
        "\nStaff approved this request: reschedule Water heater repair or replacement of Tuesday, April 6,"
        " 2027 at 9:00 AM to Tuesday, April 13, 2027 at 10:00 AM. It is done. Tell the customer."
    )


def test_rejecting_changes_no_visit(ctx):
    approval_id = request(ctx, *BOOK[:2])
    visits = rows(ctx, "visits")
    approvals.reject(ctx.conn, LATER, ctx.policy, approval_id, "Dana")

    assert rows(ctx, "visits") == visits
    assert rows(ctx, "approvals")[0]["status"] == "rejected"
    log = rows(ctx, "audit_log")[-1]
    assert (log["decision"], log["actor"], log["rule"]) == ("rejected", "staff:Dana", "R-02")
    assert ctx.crm.get(CUSTOMER)["notes"].endswith(
        "Staff rejected this request: book Leak repair (standard) for Tuesday, April 13, 2027 at 10:00 AM"
        " with a 15% discount. Nothing changed. Tell the customer."
    )


@pytest.mark.parametrize(
    ("decide", "decision", "status", "message"),
    [
        (approvals.approve, "approved", "cancelled", "A member of staff approved your request to {}. It is done."),
        (approvals.reject, "rejected", "rejected", "A member of staff did not approve your request to {}. Nothing changed."),
    ],
)
def test_the_open_conversation_gets_the_decision(ctx, monkeypatch, decide, decision, status, message):
    approval_id = request(ctx, *CANCEL[:2])
    events = []
    monkeypatch.setattr(bus, "publish", events.append)
    decide(ctx.conn, LATER, ctx.policy, approval_id, "Dana")

    visit = "cancel Water heater repair or replacement of Tuesday, April 6, 2027 at 9:00 AM"
    event = events[-1]
    assert (event["type"], event["phone"], event["message"]) == ("decision", CUSTOMER, message.format(visit))
    assert (event["approval_id"], event["decision"]) == (approval_id, decision)
    assert (event["tool"], event["input"], event["result"]["status"]) == (*CANCEL[:2], status)


def test_staff_see_the_pending_requests_with_the_exact_call(ctx):
    first, second = request(ctx, *CANCEL[:2]), request(ctx, *BOOK[:2])
    [cancel, book] = approvals.pending(ctx.conn, ctx.clock, ctx.policy)

    assert (cancel["id"], cancel["rule"], cancel["tool"], cancel["input"]) == (first, "R-01", *CANCEL[:2])
    assert cancel["customer"] == {"name": ctx.crm.get(CUSTOMER)["name"], "phone": CUSTOMER}
    assert cancel["reason"] == rows(ctx, "approvals")[0]["reason"]
    assert cancel["summary"] == "cancel Water heater repair or replacement of Tuesday, April 6, 2027 at 9:00 AM"
    assert (book["id"], book["rule"]) == (second, "R-02")

    approve(ctx, first)
    assert approvals.pending(ctx.conn, ctx.clock, ctx.policy) == [book]


def test_an_approved_request_that_is_no_longer_possible_is_logged_as_failed(ctx):
    approval_id = request(ctx, *RESCHEDULE[:2])
    taken = {"service": "Leak repair", "start": NEW_TIME, "kind": "standard", "discount_pct": 0}
    assert tools.call(ctx, "book_visit", taken)["status"] == "booked"
    visits = rows(ctx, "visits")

    result = approve(ctx, approval_id)

    assert (result["status"], result["executed"]) == ("failed", False)
    assert rows(ctx, "visits") == visits
    log = rows(ctx, "audit_log")[-1]
    assert (log["decision"], log["actor"], json.loads(log["result"])) == ("approved", "staff:Dana", result)
    assert "It was no longer possible, so nothing changed." in ctx.crm.get(CUSTOMER)["notes"]


@pytest.mark.parametrize("decide", [approvals.approve, approvals.reject])
def test_a_request_is_decided_only_once(ctx, decide):
    approval_id = request(ctx, *BOOK[:2])
    approve(ctx, approval_id)
    before = state(ctx)
    for number in (approval_id, 999):
        with pytest.raises(approvals.NotPending):
            decide(ctx.conn, LATER, ctx.policy, number, "Sam")
    assert state(ctx) == before


def test_if_the_log_fails_nothing_is_saved(ctx, monkeypatch):
    approval_id = request(ctx, *CANCEL[:2])
    before = state(ctx)

    def fail(*_, **__):
        raise OSError("disk full")

    monkeypatch.setattr(audit, "record", fail)
    with pytest.raises(OSError):
        approve(ctx, approval_id)
    assert state(ctx) == before
