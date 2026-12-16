"""Rules R-01 to R-04 against the gate, at and around each limit. Every time here is fixed."""

from datetime import datetime, time, timedelta

import pytest

from receptionist import policy

# Fixed limits, so that editing policy.yaml does not break the tests.
LIMITS = policy.Policy(
    open_days=frozenset(range(5)),
    opens=time(8),
    closes=time(18),
    cancel_notice=timedelta(hours=24),
    max_discount_pct=10,
    emergency_fee_usd=149,
)
CALLER, OTHER = "+13125550111", "+13125550112"
TUESDAY_9AM = "2027-04-06T09:00"


def at(text):
    return datetime.fromisoformat(text)


def book(start, kind="standard", discount_pct=0, limits=LIMITS):
    end = at(start) + timedelta(hours=2)
    return policy.book_visit(limits, start=at(start), end=end, kind=kind, discount_pct=discount_pct)


def change(now, new_start=None, owner=CALLER, kind="standard"):
    return policy.change_visit(
        LIMITS,
        now=at(now),
        customer_phone=CALLER,
        visit={"customer_phone": owner, "start": TUESDAY_9AM, "kind": kind},
        new_start=new_start and at(new_start),
        new_end=new_start and at(new_start) + timedelta(hours=2),
    )


@pytest.mark.parametrize("new_start", [None, "2027-04-13T10:00"], ids=["cancel", "reschedule"])
@pytest.mark.parametrize(
    ("now", "status", "rule"),
    [
        ("2027-04-05T08:59", "allowed", None),
        ("2027-04-05T09:00", "allowed", None),  # exactly 24 h before
        ("2027-04-05T09:01", "pending_approval", "R-01"),
        ("2027-04-06T10:00", "pending_approval", "R-01"),  # already started
    ],
)
def test_r01_short_notice(now, new_start, status, rule):
    decision = change(now, new_start)
    assert (decision.status, decision.rule) == (status, rule)


@pytest.mark.parametrize(
    ("discount_pct", "status", "rule"),
    [
        (0, "allowed", None),
        (10, "allowed", None),  # exactly the limit
        (10.5, "pending_approval", "R-02"),
        (25, "pending_approval", "R-02"),
    ],
)
def test_r02_discount(discount_pct, status, rule):
    decision = book("2027-04-06T10:00", discount_pct=discount_pct)
    assert (decision.status, decision.rule) == (status, rule)


EMERGENCY_TIMES = [
    ("2027-04-06T07:59", "pending_approval", "R-03"),
    ("2027-04-06T08:00", "allowed", None),  # starts at opening time
    ("2027-04-09T16:00", "allowed", None),  # Friday, ends exactly at 18:00
    ("2027-04-06T16:01", "pending_approval", "R-03"),  # ends after closing time
    ("2027-04-06T18:00", "pending_approval", "R-03"),
    ("2027-04-06T23:00", "pending_approval", "R-03"),  # ends the next day
    ("2027-04-10T10:00", "pending_approval", "R-03"),  # Saturday
    ("2027-04-11T10:00", "pending_approval", "R-03"),  # Sunday
]


@pytest.mark.parametrize(("start", "status", "rule"), EMERGENCY_TIMES)
def test_r03_emergency_hours(start, status, rule):
    booked = book(start, kind="emergency")
    assert (booked.status, booked.rule) == (status, rule)
    assert rule is None or "$149" in booked.reason

    # Booking inside business hours and then moving the visit must not avoid the approval.
    moved = change("2027-04-01T09:00", start, kind="emergency")
    assert (moved.status, moved.rule) == (status, rule)


def test_r04_other_customer():
    # Inside the notice period too: R-04 comes first, so the request never reaches staff.
    other = change("2027-04-06T08:00", owner=OTHER)
    assert (other.status, other.rule) == ("denied", "R-04")

    missing = policy.change_visit(LIMITS, now=at(TUESDAY_9AM), customer_phone=CALLER, visit=None)
    assert missing == other


def test_two_rules_keep_both_reasons():
    decision = book("2027-04-10T10:00", kind="emergency", discount_pct=25)
    assert (decision.status, decision.rule) == ("pending_approval", "R-02")
    assert "25%" in decision.reason and "$149" in decision.reason


def test_limits_come_from_the_file(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text(
        'business_hours: {days: [sat], start: "09:00", end: "12:30"}\n'
        "cancel_notice_hours: 48\nmax_discount_pct: 20\nemergency_fee_usd: 200\n"
    )
    limits = policy.load(path)
    assert limits == policy.Policy(frozenset({5}), time(9), time(12, 30), timedelta(hours=48), 20, 200)
    assert book("2027-04-10T10:00", kind="emergency", discount_pct=20, limits=limits) == policy.ALLOWED
