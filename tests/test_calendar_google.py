"""The Google Calendar adapter, against a fake events API: no network, no token."""

import dataclasses
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

import httplib2
import pytest
from googleapiclient.errors import HttpError

from receptionist import policy, store, tools
from receptionist.calendar_google import GoogleCalendar
from receptionist.clock import Clock

NOW = datetime(2027, 4, 5, 13, 0)  # Monday
TZ = ZoneInfo("America/Chicago")
HUGO = "+13125550119"
DAY = "2027-04-13"  # A Tuesday with no visits in the seed
BOOKING = {"service": "Leak repair", "start": f"{DAY}T10:00", "kind": "standard", "discount_pct": 0}


class Request:
    def __init__(self, answer):
        self._answer = answer

    def execute(self, num_retries=0):
        return self._answer()


class FakeEvents:
    """Enough of events() for the adapter. `fail` makes every request answer with that HTTP status."""

    def __init__(self):
        self.items: dict[str, dict] = {}
        self.fail: int | None = None

    def _answer(self, answer):
        def run():
            if self.fail:
                raise HttpError(httplib2.Response({"status": self.fail}), b"{}")
            return answer()

        return Request(run)

    def add(self, start, end, **extra) -> str:
        event_id = f"event{len(self.items) + 1}"
        self.items[event_id] = {"id": event_id, "start": start, "end": end, **extra}
        return event_id

    def insert(self, calendarId, body):
        return self._answer(lambda: self.items[self.add(body["start"], body["end"], body=body)])

    def patch(self, calendarId, eventId, body):
        return self._answer(lambda: self.items[eventId].update(body) or self.items[eventId])

    def delete(self, calendarId, eventId):
        def run():
            if eventId not in self.items:
                raise HttpError(httplib2.Response({"status": 410}), b"{}")
            del self.items[eventId]
            return {}

        return self._answer(run)

    def list(self, calendarId, timeMin, timeMax, singleEvents, pageToken=None):
        def moment(value):
            if "dateTime" in value:
                at = datetime.fromisoformat(value["dateTime"])
                return at if at.tzinfo else at.replace(tzinfo=ZoneInfo(value["timeZone"]))
            return datetime.fromisoformat(value["date"]).replace(tzinfo=TZ)

        start, end = datetime.fromisoformat(timeMin), datetime.fromisoformat(timeMax)
        items = [e for e in self.items.values() if moment(e["start"]) < end and moment(e["end"]) > start]
        return self._answer(lambda: {"items": items})


@pytest.fixture
def ctx(tmp_path):
    """Hugo's session, on a temporary database with the seed, with the Google calendar."""
    with closing(store.connect(tmp_path / "test.db")) as conn:
        store.reset(conn, NOW)
        session_id = conn.execute(
            "INSERT INTO sessions (customer_phone, channel, started_at) VALUES (?, 'chat', ?)", (HUGO, NOW.isoformat())
        ).lastrowid
        conn.commit()
        plain = tools.Context.for_session(conn, Clock(NOW), policy.load(), session_id)
        yield dataclasses.replace(plain, calendar=GoogleCalendar(conn, FakeEvents(), "calendar", TZ))


def busy(ctx):
    return ctx.calendar.busy(datetime.fromisoformat(f"{DAY}T00:00"), datetime.fromisoformat(f"{DAY}T23:59"))


def at(hour):
    return datetime.fromisoformat(f"{DAY}T{hour:02}:00")


def test_a_booking_is_also_an_event_and_counts_once(ctx):
    result = tools.call(ctx, "book_visit", BOOKING)

    assert result["status"] == "booked"
    visit = ctx.conn.execute("SELECT * FROM visits WHERE id = ?", (result["visit_id"],)).fetchone()
    event = ctx.calendar._events.items[visit["calendar_event_id"]]
    assert event["start"] == {"dateTime": f"{DAY}T10:00:00", "timeZone": "America/Chicago"}
    assert event["body"]["summary"].startswith("Leak repair: ")
    assert busy(ctx) == [(at(10), at(12))]


def test_other_events_are_busy_time(ctx):
    events = ctx.calendar._events
    events.add({"dateTime": f"{DAY}T14:00:00Z"}, {"dateTime": f"{DAY}T15:00:00Z"})  # 9 to 10 AM in Chicago
    events.add({"dateTime": f"{DAY}T15:00:00-05:00"}, {"dateTime": f"{DAY}T16:00:00-05:00"}, transparency="transparent")

    assert busy(ctx) == [(at(9), at(10))]
    result = tools.call(ctx, "book_visit", BOOKING | {"start": f"{DAY}T08:00"})
    assert (result["status"], result["reason"][:20]) == ("failed", "That time is taken. ")
    assert ctx.conn.execute("SELECT count(*) FROM visits WHERE start LIKE ?", (f"{DAY}%",)).fetchone()[0] == 0


def test_a_day_long_event_takes_the_day(ctx):
    ctx.calendar._events.add({"date": DAY}, {"date": "2027-04-14"})

    assert busy(ctx) == [(at(0), datetime.fromisoformat("2027-04-14T00:00"))]


def test_moving_and_cancelling_change_the_event(ctx):
    visit_id = tools.call(ctx, "book_visit", BOOKING)["visit_id"]
    event_id = ctx.conn.execute("SELECT calendar_event_id FROM visits WHERE id = ?", (visit_id,)).fetchone()[0]
    events = ctx.calendar._events

    ctx.calendar.move(visit_id, at(14), at(16))
    assert events.items[event_id]["start"]["dateTime"] == f"{DAY}T14:00:00"
    assert ctx.calendar.busy(at(9), at(13)) == []

    del events.items[event_id]  # Someone deleted it in the calendar: cancelling still works.
    ctx.calendar.cancel(visit_id)
    assert ctx.conn.execute("SELECT status FROM visits WHERE id = ?", (visit_id,)).fetchone()[0] == "cancelled"


def test_when_google_fails_nothing_is_saved(ctx):
    before = ctx.conn.execute("SELECT count(*) FROM visits").fetchone()[0]
    ctx.calendar._events.fail = 503

    result = tools.call(ctx, "book_visit", BOOKING)

    assert result["status"] == "failed" and "could not be reached" in result["reason"]
    assert ctx.conn.execute("SELECT count(*) FROM visits").fetchone()[0] == before
    log = ctx.conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    assert (log["tool"], log["decision"]) == ("book_visit", "allowed")


def test_moving_a_visit_from_the_seed_puts_it_in_the_calendar(ctx):
    hugos_visit = 210  # From the seed: Thursday, April 8 at 4 PM, with no event
    ctx.calendar.move(hugos_visit, at(10), at(12))

    event_id = ctx.conn.execute("SELECT calendar_event_id FROM visits WHERE id = ?", (hugos_visit,)).fetchone()[0]
    event = ctx.calendar._events.items[event_id]
    assert event["start"]["dateTime"] == f"{DAY}T10:00:00"
    assert event["body"]["description"].startswith(f"Visit {hugos_visit}, ")
    assert busy(ctx) == [(at(10), at(12))]


def test_sessions_use_google_only_with_a_calendar_id(tmp_path, monkeypatch):
    from receptionist import calendar_google

    monkeypatch.setattr(calendar_google, "events_api", FakeEvents)
    with closing(store.connect(tmp_path / "test.db")) as conn:
        assert isinstance(tools.calendar(conn), tools.SqliteCalendar)
        monkeypatch.setenv("GOOGLE_CALENDAR_ID", "calendar")
        assert isinstance(tools.calendar(conn), GoogleCalendar)
