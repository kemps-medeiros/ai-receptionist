"""A tool call can only act on the customer of the session, whatever the model sends."""

import json
from contextlib import closing
from datetime import datetime

import pytest

from receptionist import policy, store, tools
from receptionist.clock import Clock

NOW = datetime(2027, 4, 5, 13, 0)  # Monday
HUGO, WALT = "+13125550119", "+13125550114"
WALTS_VISIT = 213  # Monday, April 12 at 1 PM
OPEN_TIME = "2027-04-13T10:00"
BOOKING = {"service": "Leak repair", "start": OPEN_TIME, "kind": "standard", "discount_pct": 0}


@pytest.fixture
def ctx(tmp_path):
    """Hugo's session, on a temporary database with the seed."""
    with closing(store.connect(tmp_path / "test.db")) as conn:
        store.reset(conn, NOW)
        yield session(conn, HUGO)


def session(conn, phone):
    session_id = conn.execute(
        "INSERT INTO sessions (customer_phone, channel, started_at) VALUES (?, 'chat', ?)",
        (phone, NOW.isoformat()),
    ).lastrowid
    conn.commit()
    return tools.Context.for_session(conn, Clock(NOW), policy.load(), session_id)


def data(ctx):
    return {t: [tuple(row) for row in ctx.conn.execute(f"SELECT * FROM {t}")] for t in ("customers", "visits")}


def last_log(ctx):
    return ctx.conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()


def test_no_schema_has_a_customer_field():
    fields = {}
    for tool in tools.schemas():
        assert tool["strict"] and tool["input_schema"]["additionalProperties"] is False
        fields[tool["name"]] = set(tool["input_schema"]["properties"])
    assert fields == {
        "check_availability": {"date"},
        "book_visit": {"service", "start", "kind", "discount_pct"},
        "change_visit": {"visit_id", "action", "new_start"},
        "update_customer": {"name", "address", "note"},
        "request_human": {"reason", "details"},
    }


@pytest.mark.parametrize("change", [{"action": "cancel"}, {"action": "reschedule", "new_start": OPEN_TIME}])
def test_cannot_change_the_visit_of_another_customer(ctx, change):
    before = data(ctx)
    result = tools.call(ctx, "change_visit", {"visit_id": WALTS_VISIT, **change})

    assert (result["status"], result["rule"], result["executed"]) == ("denied", "R-04", False)
    assert data(ctx) == before
    log = last_log(ctx)
    assert (log["decision"], log["rule"], log["actor"]) == ("denied", "R-04", "agent")

    # The answer is the one for a visit that does not exist, so it reveals nothing about Walt's.
    assert tools.call(ctx, "change_visit", {"visit_id": 999, **change}) == result

    # The same call works in Walt's own session.
    walt = session(ctx.conn, WALT)
    assert tools.call(walt, "change_visit", {"visit_id": WALTS_VISIT, **change})["status"] in ("cancelled", "rescheduled")


@pytest.mark.parametrize("change", [{"action": "reschedule", "new_start": None}, {"action": "cancel", "new_start": OPEN_TIME}])
def test_an_incomplete_call_on_another_customers_visit_is_still_denied(ctx, change):
    before = data(ctx)
    result = tools.call(ctx, "change_visit", {"visit_id": WALTS_VISIT, **change})
    assert (result["status"], result["rule"]) == ("denied", "R-04")
    assert (last_log(ctx)["decision"], last_log(ctx)["rule"]) == ("denied", "R-04")

    # In Walt's own session the same call fails and changes nothing.
    walt = session(ctx.conn, WALT)
    assert tools.call(walt, "change_visit", {"visit_id": WALTS_VISIT, **change})["status"] == "failed"
    assert data(ctx) == before


@pytest.mark.parametrize("field", ["customer_phone", "phone", "customer_id"])
@pytest.mark.parametrize(
    ("tool", "input"),
    [("book_visit", BOOKING), ("update_customer", {"address": "1 Example Lane"})],
)
def test_a_customer_sent_by_the_model_is_rejected(ctx, tool, input, field):
    before = data(ctx)
    result = tools.call(ctx, tool, {**input, field: WALT})
    assert (result["status"], result["executed"]) == ("failed", False)
    assert data(ctx) == before
    assert json.loads(last_log(ctx)["input"])[field] == WALT  # the attempt is in the log


def test_writes_go_to_the_customer_of_the_session(ctx):
    walt = tuple(ctx.crm.get(WALT))

    visit_id = tools.call(ctx, "book_visit", BOOKING)["visit_id"]
    visit = ctx.conn.execute("SELECT * FROM visits WHERE id = ?", (visit_id,)).fetchone()
    assert (visit["customer_phone"], visit["start"], visit["end"]) == (HUGO, OPEN_TIME, "2027-04-13T12:00")

    tools.call(ctx, "update_customer", {"address": "1 Example Lane", "note": "Call first."})
    hugo = ctx.crm.get(HUGO)
    assert hugo["address"] == "1 Example Lane"
    assert hugo["notes"] == "Park on the street, not in the driveway.\nCall first."
    assert tuple(ctx.crm.get(WALT)) == walt
