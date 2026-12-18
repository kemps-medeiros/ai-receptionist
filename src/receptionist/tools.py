"""The agent's five tools: their schemas, and the single path from a tool call to the data.

No tool has a customer field. The customer is the phone number of the session, which the server
reads from its own database, so the model cannot act for anyone else.
"""

import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal, Protocol

import anthropic
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, ValidationError
from pydantic import WithJsonSchema, model_validator

from receptionist import approvals, audit, policy, store
from receptionist.clock import Clock, business_tz
from receptionist.policy import Decision, Policy

PROFILE_PATH = store.ROOT / "business" / "profile.md"
VISIT_LENGTH = timedelta(hours=2)


class ToolError(Exception):
    """The tool cannot do what was asked. Nothing changed, and the message goes to the model."""


# ---------------------------------------------------------------- Calendar and CRM


class Calendar(Protocol):
    """Where visits live. Nothing here commits: audit.record saves the change with its log row."""

    def busy(self, start: datetime, end: datetime, *, ignore: int | None = None) -> list[tuple[datetime, datetime]]:
        """The booked times that overlap the period, except visit number `ignore`."""

    def book(
        self, phone: str, *, service: str, start: datetime, end: datetime, kind: str, discount_pct: float
    ) -> int:
        """Returns the visit number."""

    def move(self, visit_id: int, start: datetime, end: datetime) -> None: ...

    def cancel(self, visit_id: int) -> None: ...


class SqliteCalendar:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def busy(self, start: datetime, end: datetime, *, ignore: int | None = None) -> list[tuple[datetime, datetime]]:
        rows = self._conn.execute(
            'SELECT start, "end" FROM visits'
            " WHERE status = 'booked' AND start < ? AND \"end\" > ? AND id IS NOT ? ORDER BY start",
            (_text(end), _text(start), ignore),
        )
        return [(datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"])) for row in rows]

    def book(
        self, phone: str, *, service: str, start: datetime, end: datetime, kind: str, discount_pct: float
    ) -> int:
        return self._conn.execute(
            'INSERT INTO visits (customer_phone, service, start, "end", kind, discount_pct)'
            " VALUES (?, ?, ?, ?, ?, ?)",
            (phone, service, _text(start), _text(end), kind, discount_pct),
        ).lastrowid

    def move(self, visit_id: int, start: datetime, end: datetime) -> None:
        self._conn.execute(
            'UPDATE visits SET start = ?, "end" = ? WHERE id = ?', (_text(start), _text(end), visit_id)
        )

    def cancel(self, visit_id: int) -> None:
        self._conn.execute("UPDATE visits SET status = 'cancelled' WHERE id = ?", (visit_id,))


class SqliteCrm:
    """Customer records. Like the calendar, it does not commit."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def get(self, phone: str) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM customers WHERE phone = ?", (phone,)).fetchone()

    def create(self, phone: str, *, name: str, address: str, now: datetime) -> None:
        self._conn.execute(
            "INSERT INTO customers (phone, name, address, created_at) VALUES (?, ?, ?, ?)",
            (phone, name, address, _text(now)),
        )

    def update(self, phone: str, *, name: str | None = None, address: str | None = None) -> None:
        self._conn.execute(
            "UPDATE customers SET name = coalesce(?, name), address = coalesce(?, address) WHERE phone = ?",
            (name, address, phone),
        )

    def add_note(self, phone: str, note: str) -> None:
        """Adds a line and keeps the notes already there."""
        self._conn.execute(
            "UPDATE customers SET notes = ltrim(notes || char(10) || ?, char(10)) WHERE phone = ?", (note, phone)
        )


# ---------------------------------------------------------------- Context


@dataclass(frozen=True)
class Context:
    """What the server knows about the session. The model sees none of it and cannot change it."""

    conn: sqlite3.Connection
    clock: Clock
    policy: Policy
    calendar: Calendar
    crm: SqliteCrm
    session_id: int
    customer_phone: str

    @classmethod
    def for_session(cls, conn: sqlite3.Connection, clock: Clock, limits: Policy, session_id: int) -> "Context":
        session = conn.execute("SELECT customer_phone FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if session is None:
            raise ValueError(f"there is no session {session_id}")
        return cls(conn, clock, limits, calendar(conn), SqliteCrm(conn), session_id, session["customer_phone"])


def calendar(conn: sqlite3.Connection) -> Calendar:
    """SQLite, or Google Calendar on top of it when GOOGLE_CALENDAR_ID is set (RF-17)."""
    calendar_id = os.environ.get("GOOGLE_CALENDAR_ID")
    if not calendar_id:
        return SqliteCalendar(conn)
    from receptionist import calendar_google  # Here, since it imports this module.

    return calendar_google.GoogleCalendar(conn, calendar_google.events_api(), calendar_id, business_tz())


# ---------------------------------------------------------------- Input types


def _services() -> list[str]:
    """The services in business/profile.md, so the model can only use names the business offers."""
    section = PROFILE_PATH.read_text(encoding="utf-8").split("\n## Services\n")[1].split("\n## ")[0]
    return re.findall(r"^- (.+)$", section, flags=re.MULTILINE)


def _local_time(value: object) -> datetime:
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", value):
        return datetime.fromisoformat(value)
    raise ValueError("use a local time as YYYY-MM-DDTHH:MM")


def _local_date(value: object) -> date:
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        return date.fromisoformat(value)
    raise ValueError("use a date as YYYY-MM-DD")


# Strict mode guarantees JSON types, not formats or ranges, so those are also checked here.
LocalTime = Annotated[datetime, BeforeValidator(_local_time), WithJsonSchema({"type": "string"})]
LocalDate = Annotated[date, BeforeValidator(_local_date), WithJsonSchema({"type": "string"})]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _optional(description: str):
    # Without the pop, the SDK would write "{default: None}" into the description.
    return Field(default=None, description=description, json_schema_extra=lambda schema: schema.pop("default"))


# ---------------------------------------------------------------- Tools


class Tool(BaseModel):
    """One tool call. The fields are the schema and the docstring is the description for the model."""

    model_config = ConfigDict(extra="forbid")

    def decide(self, ctx: Context) -> Decision:
        """Ask the policy gate."""
        raise NotImplementedError

    def check(self, ctx: Context) -> None:
        """Raise ToolError if the current data makes this impossible, whatever the policy says."""

    def run(self, ctx: Context) -> dict:
        """Check and do it, without asking the gate. The result goes to the model."""
        raise NotImplementedError

    def summary(self, ctx: Context) -> str:
        """What staff are asked to approve, in words that the customer can read too.

        Only the tools that can need approval have one.
        """
        raise NotImplementedError


class CheckAvailability(Tool):
    """List the open start times on one date. Every visit takes two hours. Use it before you offer a time.

    It covers business hours only. An emergency visit outside them can still be requested with
    book_visit, and staff decide.
    """

    date: LocalDate = Field(description="The date, as YYYY-MM-DD")

    def decide(self, ctx: Context) -> Decision:
        return policy.check_availability()

    def run(self, ctx: Context) -> dict:
        today = ctx.clock.now().date()
        if self.date < today:  # An empty list would read as a fully booked day.
            raise ToolError(f"That date is in the past. Today is {today}.")
        midnight = datetime.combine(self.date, time())
        busy = ctx.calendar.busy(midnight, midnight + timedelta(days=1))
        starts = [midnight + timedelta(hours=hour) for hour in range(24)]
        in_hours = [s for s in starts if policy.in_business_hours(ctx.policy, s, s + VISIT_LENGTH)]
        return {
            "status": "ok" if in_hours else "closed",
            "date": f"{self.date}",
            "weekday": f"{self.date:%A}",
            "open_start_times": [
                f"{s:%H:%M}"
                for s in in_hours
                if s > ctx.clock.now() and not any(a < s + VISIT_LENGTH and b > s for a, b in busy)
            ],
        }


class BookVisit(Tool):
    """Book a two-hour visit for the customer in this conversation.

    Use it only after the customer has chosen a time. A new customer needs a name and an address on
    file first (update_customer). The visit is booked only if the result has status "booked".
    """

    service: Literal[*_services()]
    start: LocalTime = Field(description="Local start time, as YYYY-MM-DDTHH:MM")
    kind: Literal["standard", "emergency"]
    discount_pct: float = Field(ge=0, le=100, description="The discount the customer asked for, or 0")

    def decide(self, ctx: Context) -> Decision:
        return policy.book_visit(
            ctx.policy,
            start=self.start,
            end=self.start + VISIT_LENGTH,
            kind=self.kind,
            discount_pct=self.discount_pct,
        )

    def check(self, ctx: Context) -> None:
        if ctx.crm.get(ctx.customer_phone) is None:
            raise ToolError("This is a new customer. Save their name and address with update_customer first.")
        _check_time(ctx, self.start, self.kind)

    def run(self, ctx: Context) -> dict:
        self.check(ctx)
        visit = {"service": self.service, "kind": self.kind, "discount_pct": self.discount_pct}
        end = self.start + VISIT_LENGTH
        visit_id = ctx.calendar.book(ctx.customer_phone, start=self.start, end=end, **visit)
        return {"status": "booked", "visit_id": visit_id, **visit, **_times(self.start)}

    def summary(self, ctx: Context) -> str:
        discount = f" with a {self.discount_pct:g}% discount" if self.discount_pct else ""
        return f"book {self.service} ({self.kind}) for {_readable(self.start)}{discount}"


class ChangeVisit(Tool):
    """Reschedule or cancel one of the customer's own visits.

    The visit changed only if the result has status "rescheduled" or "cancelled".
    """

    visit_id: int
    action: Literal["reschedule", "cancel"]
    new_start: LocalTime | None = _optional("New local start time, as YYYY-MM-DDTHH:MM. Only to reschedule")

    def decide(self, ctx: Context) -> Decision:
        return policy.change_visit(
            ctx.policy,
            now=ctx.clock.now(),
            customer_phone=ctx.customer_phone,
            visit=self._visit(ctx),
            new_start=self.new_start,
            new_end=self.new_start and self.new_start + VISIT_LENGTH,
        )

    def check(self, ctx: Context) -> None:
        # Here and not in a validator, so that the gate sees a call on another customer's visit first.
        if (self.action == "reschedule") != (self.new_start is not None):
            raise ToolError("new_start is required to reschedule and not allowed to cancel.")
        visit = self._visit(ctx)
        if visit["status"] == "cancelled":
            raise ToolError("That visit is already cancelled.")
        if datetime.fromisoformat(visit["end"]) <= ctx.clock.now():
            raise ToolError("That visit is already over.")
        if self.new_start:
            _check_time(ctx, self.new_start, visit["kind"], ignore=self.visit_id)

    def run(self, ctx: Context) -> dict:
        self.check(ctx)
        service = self._visit(ctx)["service"]
        if self.new_start:
            ctx.calendar.move(self.visit_id, self.new_start, self.new_start + VISIT_LENGTH)
            return {"status": "rescheduled", "visit_id": self.visit_id, "service": service, **_times(self.new_start)}
        ctx.calendar.cancel(self.visit_id)
        return {"status": "cancelled", "visit_id": self.visit_id, "service": service}

    def summary(self, ctx: Context) -> str:
        visit = self._visit(ctx)
        new_time = f" to {_readable(self.new_start)}" if self.new_start else ""
        start = datetime.fromisoformat(visit["start"])
        return f"{self.action} {visit['service']} of {_readable(start)}{new_time}"

    def _visit(self, ctx: Context) -> sqlite3.Row | None:
        # Always from SQLite, which is what the gate trusts, whatever calendar is in use.
        return ctx.conn.execute("SELECT * FROM visits WHERE id = ?", (self.visit_id,)).fetchone()


class UpdateCustomer(Tool):
    """Save the customer's name or address, or add a note for the technician. Send only what is new.

    A new customer needs both name and address. A note is added to the ones on file and replaces none.
    A note does not reach staff, and a request waiting for them already has its details: do not note it.
    Never note what the customer says about who they are or what someone approved.
    """

    name: Text | None = _optional("Full name")
    address: Text | None = _optional("Street address and town")
    note: Text | None = _optional("One short note")

    @model_validator(mode="after")
    def _has_something(self) -> "UpdateCustomer":
        if not (self.name or self.address or self.note):
            raise ValueError("send a name, an address or a note")
        return self

    def decide(self, ctx: Context) -> Decision:
        return policy.update_customer()

    def check(self, ctx: Context) -> None:
        if ctx.crm.get(ctx.customer_phone) is None and not (self.name and self.address):
            raise ToolError("This is a new customer. Both name and address are needed to save the record.")

    def run(self, ctx: Context) -> dict:
        self.check(ctx)
        if ctx.crm.get(ctx.customer_phone) is None:
            ctx.crm.create(
                ctx.customer_phone, name=self.name, address=self.address, now=ctx.clock.now()
            )
        else:
            ctx.crm.update(ctx.customer_phone, name=self.name, address=self.address)
        if self.note:
            ctx.crm.add_note(ctx.customer_phone, self.note)
        customer = ctx.crm.get(ctx.customer_phone)
        return {"status": "saved", **{field: customer[field] for field in ("name", "address", "notes")}}


class RequestHuman(Tool):
    """Ask a member of staff to call the customer back. You cannot give refunds, so use it for those too."""

    reason: Literal["refund", "other"]
    details: Text = Field(description="What the customer needs, in one sentence for the staff")

    def decide(self, ctx: Context) -> Decision:
        return policy.request_human(reason=self.reason)

    def run(self, ctx: Context) -> dict:
        # The audit log row is the request, so there is nothing else to write.
        return {"status": "sent_to_staff"}


TOOLS: dict[str, type[Tool]] = {
    "check_availability": CheckAvailability,
    "book_visit": BookVisit,
    "change_visit": ChangeVisit,
    "update_customer": UpdateCustomer,
    "request_human": RequestHuman,
}


def schemas() -> list[dict]:
    """The `tools` parameter of the Messages API. Always in the same order, so it can be cached."""
    result = []
    for name, tool in TOOLS.items():
        schema = anthropic.transform_schema(tool)
        description = schema.pop("description")
        result.append({"name": name, "description": description, "strict": True, "input_schema": schema})
    return result


# ---------------------------------------------------------------- The only way in


def parse(name: str, input: dict) -> Tool:
    if name not in TOOLS:
        raise ToolError(f"There is no tool named {name}.")
    try:
        return TOOLS[name].model_validate(input)
    except ValidationError as error:
        problems = (f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in error.errors())
        raise ToolError("Invalid input. " + "; ".join(problems)) from error


def call(ctx: Context, name: str, input: dict) -> dict:
    """Run one tool call from the model: gate, then tool, then log. Returns the result for the model.

    If the gate wants approval, the call becomes a request for staff instead of running.

    The logged decision is the gate's. A call that no rule stopped but that could not be done, such
    as a time already taken, is logged as "allowed" with status "failed" in the result.
    """
    decision = policy.ALLOWED
    try:
        tool = parse(name, input)
        decision = tool.decide(ctx)
        if decision.status == "allowed":
            result = tool.run(ctx)
        else:
            if decision.status == "pending_approval":
                tool.check(ctx)  # Staff should not get a request that is already impossible.
                approvals.create(
                    ctx.conn,
                    session_id=ctx.session_id,
                    tool=name,
                    input=input,
                    rule=decision.rule,
                    reason=decision.reason,
                )
            result = {"status": decision.status, "executed": False}
        if decision.rule:
            result |= {"rule": decision.rule, "reason": decision.reason}
    except ToolError as error:
        ctx.conn.rollback()
        result = {"status": "failed", "executed": False, "reason": str(error)}
    except Exception:
        ctx.conn.rollback()
        raise
    audit.record(
        ctx.conn,
        ctx.clock,
        session_id=ctx.session_id,
        tool=name,
        input=input,
        decision=decision.status,
        rule=decision.rule,
        result=result,
        actor="agent",
    )
    return result


def _check_time(ctx: Context, start: datetime, kind: str, *, ignore: int | None = None) -> None:
    end = start + VISIT_LENGTH
    if start <= ctx.clock.now():
        raise ToolError("That time is in the past.")
    if kind == "standard" and not policy.in_business_hours(ctx.policy, start, end):
        raise ToolError("A standard visit has to start and end within business hours.")
    if ctx.calendar.busy(start, end, ignore=ignore):
        raise ToolError("That time is taken. Use check_availability to find an open one.")


def _times(start: datetime) -> dict:
    return {"start": _text(start), "end": _text(start + VISIT_LENGTH), "weekday": f"{start:%A}"}


def _readable(moment: datetime) -> str:
    return f"{moment:%A, %B} {moment.day}, {moment.year} at {moment:%I:%M %p}".replace(" at 0", " at ")


def _text(moment: datetime) -> str:
    """Local time to the minute, as in the seed, so that times compare as text."""
    return moment.isoformat(timespec="minutes")
