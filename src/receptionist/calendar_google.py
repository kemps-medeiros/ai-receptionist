"""Google Calendar as the calendar (RF-17, DT-05), on top of SQLite.

Visits stay in SQLite, which is what the gate trusts, and each one is also an event in a real
calendar; its ID goes in visits.calendar_event_id. Any other event in that calendar is busy time.
The visits from the seed have no event until one is moved. Turned on by GOOGLE_CALENDAR_ID.

Like SqliteCalendar, nothing here commits. Google has no transaction, though: an event is created,
moved or deleted at once. When Google fails, the tool fails with ToolError, which also undoes the
SQLite change. What is left is an event without a visit if the log row then fails to save, and an
event without a visit is only busy time, as for any other event.
"""

import logging
import os
import sqlite3
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import google_auth_httplib2
import httplib2
from google.auth.exceptions import GoogleAuthError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from receptionist import store
from receptionist.tools import SqliteCalendar, ToolError

TOKEN_PATH = store.ROOT / "data" / "google-token.json"
SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
TIMEOUT = 10  # Seconds for each request to Google.
RETRIES = 2
UNREACHABLE = "The calendar could not be reached, so nothing changed. Please try again in a moment."

log = logging.getLogger("receptionist.calendar")


def events_api(token_path: Path = TOKEN_PATH):
    """The Calendar API's events, signed in with the token that `receptionist google-auth` saved.

    The token is only read: the access token is renewed in memory, as in the container.
    """
    if not token_path.exists():
        raise ValueError(f"there is no Google token in {token_path}: run `receptionist google-auth` first")
    credentials = Credentials.from_authorized_user_file(token_path, SCOPES)
    http = google_auth_httplib2.AuthorizedHttp(credentials, http=httplib2.Http(timeout=TIMEOUT))
    return build("calendar", "v3", http=http, cache_discovery=False).events()


def check(calendar_id: str, token_path: Path = TOKEN_PATH) -> None:
    """Raises ValueError if the calendar cannot be read now, as when the sign-in has expired."""
    try:
        events_api(token_path).list(calendarId=calendar_id, maxResults=1).execute(num_retries=RETRIES)
    except GoogleAuthError as error:
        raise ValueError(
            f"the Google sign-in does not work anymore ({error}): run `receptionist google-auth` again,"
            " or remove GOOGLE_CALENDAR_ID to keep the calendar in SQLite only"
        ) from error
    except (HttpError, OSError, httplib2.HttpLib2Error) as error:
        raise ValueError(f"could not read the Google calendar in GOOGLE_CALENDAR_ID: {error}") from error


def google_auth(open_browser: bool = True, token_path: Path = TOKEN_PATH) -> None:
    """The consent in the browser, once, on the host. Saves the token, readable only by its owner."""
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET")
    if not (client_id and client_secret):
        raise ValueError("set GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET, in the environment or in .env")
    client = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    }
    flow = InstalledAppFlow.from_client_config(client, SCOPES)
    credentials = flow.run_local_server(
        port=0, open_browser=open_browser, timeout_seconds=1800, prompt="select_account consent"
    )
    token_path.parent.mkdir(exist_ok=True)
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as file:
        file.write(credentials.to_json())


class GoogleCalendar:
    def __init__(self, conn: sqlite3.Connection, events, calendar_id: str, tz: ZoneInfo):
        self._conn = conn
        self._sqlite = SqliteCalendar(conn)
        self._events = events
        self._calendar_id = calendar_id
        self._tz = tz

    def busy(self, start: datetime, end: datetime, *, ignore: int | None = None) -> list[tuple[datetime, datetime]]:
        booked = self._sqlite.busy(start, end, ignore=ignore)
        visits = {
            row[0] for row in self._conn.execute("SELECT calendar_event_id FROM visits WHERE calendar_event_id IS NOT NULL")
        }
        others = [
            self._period(event)
            for event in self._list(start, end)
            if event["id"] not in visits and event.get("status") != "cancelled" and event.get("transparency") != "transparent"
        ]
        return sorted(booked + others)

    def book(
        self, phone: str, *, service: str, start: datetime, end: datetime, kind: str, discount_pct: float
    ) -> int:
        visit_id = self._sqlite.book(phone, service=service, start=start, end=end, kind=kind, discount_pct=discount_pct)
        self._add_event(visit_id)
        return visit_id

    def move(self, visit_id: int, start: datetime, end: datetime) -> None:
        self._sqlite.move(visit_id, start, end)
        if event_id := self._event_id(visit_id):
            self._run(self._events.patch(calendarId=self._calendar_id, eventId=event_id, body=self._times(start, end)))
        else:
            self._add_event(visit_id)

    def cancel(self, visit_id: int) -> None:
        self._sqlite.cancel(visit_id)
        if event_id := self._event_id(visit_id):
            self._run(self._events.delete(calendarId=self._calendar_id, eventId=event_id), missing_ok=True)

    def _add_event(self, visit_id: int) -> None:
        """The event for a visit, from what SQLite has now, and its ID saved in the visit."""
        visit = self._conn.execute(
            "SELECT visits.*, name, address FROM visits JOIN customers ON phone = customer_phone WHERE visits.id = ?",
            (visit_id,),
        ).fetchone()
        discount = f" Discount: {visit['discount_pct']:g}%." if visit["discount_pct"] else ""
        body = {
            "summary": f"{visit['service']}: {visit['name']}",
            "location": visit["address"],
            "description": f"Visit {visit_id}, {visit['kind']}. Caller ID {visit['customer_phone']}.{discount}",
            **self._times(datetime.fromisoformat(visit["start"]), datetime.fromisoformat(visit["end"])),
        }
        event = self._run(self._events.insert(calendarId=self._calendar_id, body=body))
        self._conn.execute("UPDATE visits SET calendar_event_id = ? WHERE id = ?", (event["id"], visit_id))

    def _event_id(self, visit_id: int) -> str | None:
        """None for the visits from the seed that were never moved: they are only in SQLite."""
        row = self._conn.execute("SELECT calendar_event_id FROM visits WHERE id = ?", (visit_id,)).fetchone()
        return row and row[0]

    def _list(self, start: datetime, end: datetime) -> list[dict]:
        events, page = [], None
        while True:
            answer = self._run(
                self._events.list(
                    calendarId=self._calendar_id,
                    timeMin=start.replace(tzinfo=self._tz).isoformat(),
                    timeMax=end.replace(tzinfo=self._tz).isoformat(),
                    singleEvents=True,
                    pageToken=page,
                )
            )
            events += answer.get("items", [])
            if not (page := answer.get("nextPageToken")):
                return events

    def _period(self, event: dict) -> tuple[datetime, datetime]:
        return self._local(event["start"]), self._local(event["end"])

    def _local(self, moment: dict) -> datetime:
        """A local time without a time zone, as everywhere else. A day-long event starts at midnight."""
        if "dateTime" in moment:
            return datetime.fromisoformat(moment["dateTime"]).astimezone(self._tz).replace(tzinfo=None)
        return datetime.combine(date.fromisoformat(moment["date"]), time())

    def _times(self, start: datetime, end: datetime) -> dict:
        return {
            "start": {"dateTime": start.isoformat(), "timeZone": self._tz.key},
            "end": {"dateTime": end.isoformat(), "timeZone": self._tz.key},
        }

    def _run(self, request, *, missing_ok: bool = False) -> dict:
        """With missing_ok, an event that is not in the calendar anymore is not an error."""
        try:
            return request.execute(num_retries=RETRIES)
        except HttpError as error:
            if missing_ok and error.resp.status in (404, 410):
                return {}
            log.warning("Google Calendar answered %s: %s", error.resp.status, error.reason)
            raise ToolError(UNREACHABLE) from error
        except GoogleAuthError as error:
            log.warning("Google Calendar sign-in failed (run `receptionist google-auth` again): %s", error)
            raise ToolError(UNREACHABLE) from error
        except (OSError, httplib2.HttpLib2Error) as error:  # No network, or no answer in TIMEOUT seconds
            log.warning("Google Calendar could not be reached: %s", error)
            raise ToolError(UNREACHABLE) from error
