"""The policy gate: decides whether a tool call may run, before it runs.

One pure function per tool, with the limits from policy.yaml. The functions read no clock and no
database: the caller passes the time, the session's customer and the target visit.
"""

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Literal

import yaml

POLICY_PATH = Path(__file__).resolve().parents[2] / "policy.yaml"
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass(frozen=True)
class Policy:
    open_days: frozenset[int]  # as in datetime.weekday()
    opens: time
    closes: time
    cancel_notice: timedelta
    max_discount_pct: float
    emergency_fee_usd: float


@dataclass(frozen=True)
class Decision:
    """`rule` is the rule that fired. If two did, it is the first one and `reason` explains both."""

    status: Literal["allowed", "pending_approval", "denied"]
    rule: str | None = None
    reason: str | None = None


ALLOWED = Decision("allowed")


def load(path: Path = POLICY_PATH) -> Policy:
    limits = yaml.safe_load(path.read_text(encoding="utf-8"))
    hours = limits["business_hours"]
    return Policy(
        open_days=frozenset(DAYS.index(day) for day in hours["days"]),
        opens=time.fromisoformat(hours["start"]),
        closes=time.fromisoformat(hours["end"]),
        cancel_notice=timedelta(hours=limits["cancel_notice_hours"]),
        max_discount_pct=limits["max_discount_pct"],
        emergency_fee_usd=limits["emergency_fee_usd"],
    )


def check_availability() -> Decision:
    return ALLOWED


def update_customer() -> Decision:
    return ALLOWED


def book_visit(policy: Policy, *, start: datetime, end: datetime, kind: str, discount_pct: float) -> Decision:
    fired = []
    if discount_pct > policy.max_discount_pct:
        fired.append(
            ("R-02", f"Discount of {discount_pct:g}% is above the {policy.max_discount_pct:g}% limit.")
        )
    if kind == "emergency" and not _in_business_hours(policy, start, end):
        fired.append(_emergency_outside_hours(policy))
    return _pending(fired)


def change_visit(
    policy: Policy,
    *,
    now: datetime,
    customer_phone: str,
    visit: sqlite3.Row | Mapping | None,
    new_start: datetime | None = None,
    new_end: datetime | None = None,
) -> Decision:
    """`visit` is the target's row in `visits`. No new_start and new_end means a cancellation."""
    if visit is None or visit["customer_phone"] != customer_phone:
        # The same answer in both cases, so it does not reveal which visit numbers exist.
        return Decision("denied", "R-04", "This customer has no visit with that number.")
    fired = []
    if datetime.fromisoformat(visit["start"]) - now < policy.cancel_notice:
        hours = policy.cancel_notice / timedelta(hours=1)
        fired.append(("R-01", f"The visit starts in less than {hours:g} hours."))
    if new_start and visit["kind"] == "emergency" and not _in_business_hours(policy, new_start, new_end):
        fired.append(_emergency_outside_hours(policy))
    return _pending(fired)


def request_human(*, reason: str) -> Decision:
    if reason == "refund":
        return Decision("allowed", "R-05", "Only staff can handle refunds.")
    return ALLOWED


def _in_business_hours(policy: Policy, start: datetime, end: datetime) -> bool:
    """The whole visit has to fit, so one that ends after closing time is outside."""
    return (
        start.weekday() in policy.open_days
        and policy.opens <= start.time()
        and end <= datetime.combine(start.date(), policy.closes)
    )


def _emergency_outside_hours(policy: Policy) -> tuple[str, str]:
    fee = f"${policy.emergency_fee_usd:g}"
    return "R-03", f"Emergency visit outside business hours. The {fee} emergency fee applies."


def _pending(fired: list[tuple[str, str]]) -> Decision:
    if not fired:
        return ALLOWED
    return Decision("pending_approval", fired[0][0], " ".join(reason for _, reason in fired))
