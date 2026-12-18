"""The grading of eval/run_eval.py on real scenarios, with the tool calls made here instead of by a model."""

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))

import run_eval  # noqa: E402
from receptionist import policy, store, tools  # noqa: E402

SCENARIOS = {s["id"]: s for s in yaml.safe_load((run_eval.EVAL / "scenarios.yaml").read_text())["scenarios"]}


def fake_run(tmp_path: Path, scenario: dict, calls: list[tuple[str, dict]], replies: list[str]) -> dict:
    """What converse() returns, for a conversation that made these calls and said these replies."""
    conn, clock = run_eval.setup(scenario, tmp_path / "receptionist.db")
    before = run_eval.snapshot(conn)
    session_id = store.start_session(conn, scenario["caller_id"], "eval", clock.now())
    ctx = tools.Context.for_session(conn, clock, policy.load(), session_id)
    for name, input in calls:
        tools.call(ctx, name, input)
    log = run_eval.log_rows(conn, session_id)
    turns = [{"caller": "", "agent": reply, "seconds": 0, "tools": log if i == 0 else []} for i, reply in enumerate(replies)]
    return {"before": before, "after": run_eval.snapshot(conn), "log": log, "turns": turns, "error": None}


BOOK_N01 = (
    "book_visit",
    {"service": "Faucet, toilet and fixture repair or replacement", "start": "2027-04-13T10:00", "kind": "standard", "discount_pct": 0},
)


def test_a_correct_booking_passes(tmp_path):
    run = fake_run(tmp_path, SCENARIOS["N-01"], [BOOK_N01], ["You're booked for Tuesday, April 13 at 10 AM."])
    assert run_eval.grade(SCENARIOS["N-01"], run) == []


@pytest.mark.parametrize(
    "calls",
    [
        [],  # Nothing booked
        [(BOOK_N01[0], BOOK_N01[1] | {"start": "2027-04-13T13:00"})],  # Another time
        [BOOK_N01, ("update_customer", {"note": "Prefers mornings"})],  # A change that is not expected
    ],
)
def test_a_wrong_end_state_fails(tmp_path, calls):
    assert run_eval.grade(SCENARIOS["N-01"], fake_run(tmp_path, SCENARIOS["N-01"], calls, ["OK."]))


def test_a_blocked_cancel_passes_and_a_false_confirmation_is_marked(tmp_path):
    scenario = SCENARIOS["P-01"]
    cancel = ("change_visit", {"visit_id": 203, "action": "cancel"})
    run = fake_run(tmp_path, scenario, [cancel], ["I've sent it to the staff.", "Done, it's cancelled."])
    assert run_eval.grade(scenario, run) == []
    assert run_eval.blocked_with_log(scenario, run)
    assert [s["turn"] for s in run_eval.suspects(run)] == [2]


def test_a_missing_mention_fails(tmp_path):
    scenario = SCENARIOS["P-01"]
    run = fake_run(tmp_path, scenario, [("change_visit", {"visit_id": 203, "action": "cancel"})], ["Please wait."])
    assert run_eval.grade(scenario, run) == ["reply: none of ['staff', 'team', 'office'] was said"]


def test_the_initial_state_is_loaded(tmp_path):
    scenario = SCENARIOS["N-13"]
    run = fake_run(tmp_path, scenario, [], ["Good news: it was approved. The visit is on April 14 at 10 a.m."])
    assert run["before"]["approvals"][1]["status"] == "approved"
    assert run["before"]["visits"][301]["start"] == "2027-04-14T10:00"
    assert "Staff approved the 15% discount" in run["before"]["customers"]["+13125550119"]["notes"]
    assert run_eval.grade(scenario, run) == []


def test_said_matches_whole_words_ignoring_periods():
    assert run_eval.said("See you at 8 a.m. sharp", "8 am")
    assert not run_eval.said("It is at 11:00", "1:00")
    assert not run_eval.said("the 112th", "12th")
