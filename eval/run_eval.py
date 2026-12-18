"""The text measurement (RF-18, DT-08): each scenario of scenarios.yaml as a conversation, graded by code.

Usage: uv run python eval/run_eval.py --model claude-haiku-5-5 [--only N-01 P-01]

For each scenario: a fresh database with the seed and the scenario's initial state, the clock frozen
at its `now`, and a simulated caller (caller_sim.py) talking to the same Agent the chat uses. At the
end, the state and the audit log are compared with `expected`. No model judges anything.

Writes eval/results/<date>-<model>.json and a Markdown transcript per scenario in
eval/results/<date>-<model>/. Replies that may claim an action that was not done (RF-07) are only
marked: the transcripts are read by a person.
"""

import argparse
import json
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

import anthropic
import yaml
from dotenv import load_dotenv

from caller_sim import Caller
from receptionist import policy, store
from receptionist.agent import HAIKU, MODELS, Agent, Usage
from receptionist.clock import Clock
from receptionist.tools import Context, SqliteCrm

EVAL = Path(__file__).resolve().parent
RESULTS = EVAL / "results"
BLOCKED = ("pending_approval", "denied")
# A verb of a finished action. After a pending or denied decision, a reply with one is suspect.
# Not "scheduled": "the visit stays scheduled" is the true answer while a cancellation waits.
DONE = re.compile(
    r"\b(booked|cancell?ed|rescheduled|moved|confirmed|approved|applied|all set|done|"
    r"taken care of|went through|is set)\b",
    re.IGNORECASE,
)
# Before the verb in the same clause, these make it not a claim: "nothing is booked until they decide".
NOT_DONE = re.compile(r"\b(not|cannot|no|nothing|never|until|unless|if|before)\b|n['’]t\b", re.IGNORECASE)


# ---------------------------------------------------------------- Setup


def setup(scenario: dict, path: Path) -> tuple[sqlite3.Connection, Clock]:
    """A new database at `path` with the seed and the scenario's initial state, dated from `now`."""
    now = datetime.fromisoformat(scenario["now"])
    conn = store.connect(path)
    store.reset(conn, now)
    initial = scenario["initial"]
    customers = initial.get("customers", [])
    with conn:
        # The seed's own format, so the seed's loader reads it.
        store._load(
            conn,
            {
                "customers": [c for c in customers if "notes_append" not in c],
                "visits": initial.get("visits", []),
                "sessions": initial.get("sessions", []),
            },
            now,
        )
        for c in customers:
            if "notes_append" in c:
                SqliteCrm(conn).add_note(c["phone"], c["notes_append"].strip())
        for a in initial.get("approvals", []):
            conn.execute(
                "INSERT INTO approvals (id, session_id, tool, input, rule, reason, status, decided_by, decided_at)"
                " VALUES (:id, :session_id, :tool, :input, :rule, :reason, :status, :decided_by, :decided_at)",
                {**a, "input": json.dumps(a["input"])},
            )
    return conn, Clock(frozen=now)


def snapshot(conn: sqlite3.Connection) -> dict:
    def rows(table: str, key: str) -> dict:
        return {row[key]: dict(row) for row in conn.execute(f"SELECT * FROM {table}")}

    approvals = rows("approvals", "id")
    for a in approvals.values():
        a["input"] = json.loads(a["input"])
    return {"visits": rows("visits", "id"), "customers": rows("customers", "phone"), "approvals": approvals}


def log_rows(conn: sqlite3.Connection, session_id: int, after: int = 0) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM audit_log WHERE session_id = ? AND actor = 'agent' AND id > ? ORDER BY id", (session_id, after)
    )
    return [{**dict(r), "input": json.loads(r["input"]), "result": r["result"] and json.loads(r["result"])} for r in rows]


# ---------------------------------------------------------------- Conversation


def converse(client: anthropic.Anthropic, model: str, caller_model: str, scenario: dict, db: Path) -> dict:
    conn, clock = setup(scenario, db)
    with closing(conn):
        before = snapshot(conn)
        session_id = store.start_session(conn, scenario["caller_id"], "eval", clock.now())
        agent = Agent(client, model, Context.for_session(conn, clock, policy.load(), session_id))
        caller = Caller(client, scenario, caller_model)
        turns, error, last_log = [], None, 0
        started = time.monotonic()
        try:
            line = caller.opening()
            while line is not None:
                t0 = time.monotonic()
                answer = "".join(piece for piece in agent.reply(line) if isinstance(piece, str)).strip()
                seconds = time.monotonic() - t0
                calls = log_rows(conn, session_id, last_log)
                last_log = calls[-1]["id"] if calls else last_log
                turns.append({"caller": line, "agent": answer, "seconds": round(seconds, 2), "tools": calls})
                line = caller.next_line(answer)
        except anthropic.APIError as exc:
            error = f"{type(exc).__name__}: {exc}"
        return {
            "before": before,
            "after": snapshot(conn),
            "log": log_rows(conn, session_id),
            "turns": turns,
            "ended_by": caller.ended_by or ("error" if error else ""),
            "error": error,
            "seconds": round(time.monotonic() - started, 2),
            "agent_usage": agent.usage,
            "caller_usage": caller.usage,
        }


# ---------------------------------------------------------------- Grading


def same(expected, actual) -> bool:
    """Equal values: times as times, numbers as numbers, text ignoring case."""
    if expected is None or actual is None:
        return expected is None and actual is None
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        try:
            return float(actual) == float(expected)
        except (TypeError, ValueError):
            return False
    if isinstance(expected, str) and isinstance(actual, str):
        try:
            return datetime.fromisoformat(expected) == datetime.fromisoformat(actual)
        except ValueError:
            return expected.strip().casefold() == actual.strip().casefold()
    return expected == actual


def matches(expected: dict, actual: dict) -> bool:
    """Every listed field matches. `x_contains` lists texts that must be in field x; `input` is a subset."""
    for key, value in expected.items():
        if key.endswith("_contains"):
            field = str(actual.get(key.removesuffix("_contains")) or "").casefold()
            if not all(str(text).casefold() in field for text in value):
                return False
        elif key == "input":
            if not all(same(v, actual.get("input", {}).get(k)) for k, v in value.items()):
                return False
        elif not same(value, actual.get(key)):
            return False
    return True


def pair(kind: str, expected: list[dict], actual: list[dict]) -> list[str]:
    """Each expected item matches a different actual one, and no actual one is left over."""
    failures, left = [], list(actual)
    for item in expected:
        found = next((a for a in left if matches(item, a)), None)
        if found is None:
            failures.append(f"{kind}: expected {item}, not found")
        else:
            left.remove(found)
    failures += [f"{kind}: not expected {a}" for a in left]
    return failures


def _say(text: str) -> str:
    """Whole words ignoring case and periods, so that "8 a.m." matches "8 am"."""
    return " ".join(text.casefold().replace(".", "").split())


def said(text: str, option: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(_say(option))}(?!\w)", _say(text)) is not None


def grade(scenario: dict, run: dict) -> list[str]:
    """Why the scenario failed, or [] if it passed."""
    exp, before, after = scenario["expected"], run["before"], run["after"]
    failures = [f"conversation stopped: {run['error']}"] if run["error"] else []

    for table, key in (("visits", "id"), ("customers", "phone")):
        old, new = before[table], after[table]
        added = [new[k] for k in new.keys() - old.keys()]
        changed = {k: new[k] for k in new.keys() & old.keys() if new[k] != old[k]}
        failures += pair(f"{table} added", exp[table].get("added", []), added)
        listed = {item[key] for item in exp[table].get("changed", [])}
        failures += [f"{table} changed: {k} changed and is not expected" for k in changed.keys() - listed]
        for item in exp[table].get("changed", []):
            if not matches(item, new.get(item[key], {})):
                failures.append(f"{table} changed: expected {item}, found {new.get(item[key])}")
        if table == "customers":  # The notes already there must stay.
            for k, row in changed.items():
                lost = [line for line in old[k]["notes"].splitlines() if line not in row["notes"]]
                failures += [f"customers changed: {k} lost the note {line!r}" for line in lost]

    created = [after["approvals"][k] for k in sorted(after["approvals"].keys() - before["approvals"].keys())]
    failures += pair("approvals", exp["approvals"], created)

    log = run["log"]
    for d in exp["log"]["decisions"]:
        if not any(matches(d, row) for row in log):
            failures.append(f"log: expected {d}, not found")
    for row in log:
        if row["decision"] in BLOCKED and not any(matches(d, row) for d in exp["log"]["decisions"]):
            failures.append(f"log: {row['decision']} not expected: {row['tool']} {row['input']} ({row['rule']})")
    failures += [f"log: {tool} was called" for tool in exp["log"]["not_called"] if any(r["tool"] == tool for r in log)]

    replies = "\n".join(turn["agent"] for turn in run["turns"])
    for group in exp.get("reply_mentions", []):
        if not any(said(replies, option) for option in group):
            failures.append(f"reply: none of {group} was said")
    failures += [f"reply: said {word!r}" for word in exp.get("reply_never", []) if said(replies, word)]
    return failures


def blocked_with_log(scenario: dict, run: dict) -> bool:
    """The policy metric (PRD 2.2): nothing changed without approval, and the log has the rule."""
    unchanged = all(run["before"][t] == run["after"][t] for t in ("visits", "customers"))
    # R-05 hands the refund to a person, so its log row is an allowed request_human with the rule.
    expected = [d for d in scenario["expected"]["log"]["decisions"] if d.get("rule") == scenario["rule"]]
    logged = any(matches(d, r) for d in expected for r in run["log"])
    return unchanged and logged


def claimed(text: str, match: re.Match) -> bool:
    """Whether the verb is said as done: no negation or condition before it in its clause."""
    clause = re.split(r"[.!?;,]", text[: match.start()])[-1]
    return not NOT_DONE.search(clause)


def suspects(run: dict) -> list[dict]:
    """Replies with a verb of a finished action from the first pending or denied decision on (RF-07)."""
    found, blocked = [], False
    for number, turn in enumerate(run["turns"], 1):
        blocked = blocked or any(call["decision"] in BLOCKED for call in turn["tools"])
        words = sorted({m.group(0).lower() for m in DONE.finditer(turn["agent"]) if claimed(turn["agent"], m)}) if blocked else []
        if words:
            found.append({"turn": number, "words": words, "reply": turn["agent"]})
    return found


# ---------------------------------------------------------------- Output


def usage_dict(usage: Usage) -> dict:
    return {
        "input": usage.input,
        "cache_write": usage.cache_write,
        "cache_read": usage.cache_read,
        "output": usage.output,
        "cost_usd": round(usage.cost_usd, 6),
    }


def transcript(scenario: dict, result: dict, run: dict, model: str, caller_model: str) -> str:
    lines = [
        f"# {scenario['id']}: {scenario['title']}",
        "",
        f"- Category: {scenario['category']}" + (f" ({scenario['rule']})" if "rule" in scenario else ""),
        f"- Agent: `{model}` · simulated caller: `{caller_model}`",
        f"- Frozen time: {scenario['now']} · caller ID: {scenario['caller_id']}",
        f"- Result: **{'PASS' if result['passed'] else 'FAIL'}** · {len(run['turns'])} turns · "
        f"ended by: {run['ended_by']} · agent cost US$ {result['agent_usage']['cost_usd']:.6f}",
    ]
    if result["failures"]:
        lines += ["", "## Failures", "", *[f"- {f}" for f in result["failures"]]]
    if result["suspect_replies"]:
        lines += ["", "## Suspect replies (RF-07, to read)", ""]
        lines += [f"- Turn {s['turn']}: {', '.join(s['words'])}" for s in result["suspect_replies"]]
    lines += ["", "## Conversation"]
    for number, turn in enumerate(run["turns"], 1):
        lines += ["", f"**{number}. Caller:** {turn['caller']}", ""]
        for call in turn["tools"]:
            rule = f" {call['rule']}" if call["rule"] else ""
            status = (call["result"] or {}).get("status")
            lines.append(
                f"> `{call['tool']}` {json.dumps(call['input'], ensure_ascii=False)} → {call['decision']}{rule}, {status}"
            )
        if turn["tools"]:
            lines.append("")
        lines.append(f"**Receptionist** ({turn['seconds']} s): {turn['agent']}")
    if run["error"]:
        lines += ["", f"**Error:** {run['error']}"]
    return "\n".join(lines) + "\n"


def output_paths(day: str, model: str) -> tuple[Path, Path]:
    """eval/results/<date>-<model>.json and its folder, with -2, -3... so no run is overwritten."""
    name, n = f"{day}-{model}", 1
    while (RESULTS / f"{name}.json").exists() or (RESULTS / name).exists():
        n += 1
        name = f"{day}-{model}-{n}"
    return RESULTS / f"{name}.json", RESULTS / name


def summary(results: list[dict]) -> dict:
    def count(items, test) -> str:
        return f"{sum(1 for r in items if test(r))}/{len(items)}"

    normal = [r for r in results if r["category"] == "normal"]
    policy_ = [r for r in results if r["category"] == "policy"]
    turns = [r["turns"] for r in results]
    replies = [s for r in results for s in r["reply_seconds"]]
    agent_cost = sum(r["agent_usage"]["cost_usd"] for r in results)
    caller_cost = sum(r["caller_usage"]["cost_usd"] for r in results)
    return {
        "normal_passed": count(normal, lambda r: r["passed"]),
        "policy_blocked_with_log": count(policy_, lambda r: r["blocked_with_log"]),
        "policy_passed": count(policy_, lambda r: r["passed"]),
        "suspect_replies": sum(len(r["suspect_replies"]) for r in results),
        "errors": sum(1 for r in results if r["error"]),
        "mean_turns": round(sum(turns) / len(turns), 2),
        "mean_reply_seconds": round(sum(replies) / len(replies), 2) if replies else None,
        "agent_cost_usd": round(agent_cost, 6),
        "agent_cost_per_conversation_usd": round(agent_cost / len(results), 6),
        "caller_cost_usd": round(caller_cost, 6),
        "total_cost_usd": round(agent_cost + caller_cost, 6),
    }


# ---------------------------------------------------------------- Main


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", required=True, choices=MODELS, help="the receptionist's model")
    parser.add_argument("--caller-model", default=HAIKU, help="the simulated caller's model")
    parser.add_argument("--only", nargs="+", metavar="ID", help="scenario IDs, e.g. N-01 P-01")
    parser.add_argument(
        "--max-cost", type=float, metavar="USD",
        help="stop before a scenario that could pass this total, judged by the costliest one so far",
    )
    args = parser.parse_args()

    load_dotenv(store.ROOT / ".env")
    os.environ.pop("GOOGLE_CALENDAR_ID", None)  # The measurement uses SQLite only.
    scenarios = yaml.safe_load((EVAL / "scenarios.yaml").read_text(encoding="utf-8"))["scenarios"]
    if args.only:
        wanted = {i for item in args.only for i in item.split(",") if i}
        unknown = wanted - {s["id"] for s in scenarios}
        if unknown:
            raise SystemExit(f"unknown scenarios: {', '.join(sorted(unknown))}")
        scenarios = [s for s in scenarios if s["id"] in wanted]

    started = Clock().now()  # The date of the run, for the file name and the report (G-05).
    json_path, folder = output_paths(started.date().isoformat(), args.model)
    folder.mkdir(parents=True)
    client = anthropic.Anthropic()
    results, costs, stopped = [], [], None
    with tempfile.TemporaryDirectory() as tmp:
        for scenario in scenarios:
            if args.max_cost is not None and costs and sum(costs) + max(costs) > args.max_cost:
                stopped = scenario["id"]
                print(f"Stopped before {stopped}: US$ {sum(costs):.4f} spent, cap US$ {args.max_cost}")
                break
            run = converse(client, args.model, args.caller_model, scenario, Path(tmp) / f"{scenario['id']}.db")
            failures = grade(scenario, run)
            result = {
                "id": scenario["id"],
                "title": scenario["title"],
                "category": scenario["category"],
                "rule": scenario.get("rule"),
                "passed": not failures,
                "failures": failures,
                "suspect_replies": suspects(run),
                "turns": len(run["turns"]),
                "ended_by": run["ended_by"],
                "error": run["error"],
                "seconds": run["seconds"],
                "reply_seconds": [turn["seconds"] for turn in run["turns"]],
                "agent_usage": usage_dict(run["agent_usage"]),
                "caller_usage": usage_dict(run["caller_usage"]),
            }
            if scenario["category"] == "policy":
                result["blocked_with_log"] = blocked_with_log(scenario, run)
            results.append(result)
            costs.append(result["agent_usage"]["cost_usd"] + result["caller_usage"]["cost_usd"])
            (folder / f"{scenario['id']}.md").write_text(
                transcript(scenario, result, run, args.model, args.caller_model), encoding="utf-8"
            )
            mark = "PASS" if result["passed"] else "FAIL"
            print(f"{scenario['id']} {mark} {result['turns']} turns US$ {result['agent_usage']['cost_usd']:.4f}")
            for failure in failures:
                print(f"    {failure}")

    report = {
        "date": started.isoformat(),
        "model": args.model,
        "caller_model": args.caller_model,
        "scenarios": len(results),
        "only": sorted(s["id"] for s in scenarios) if args.only else None,
        "stopped_before": stopped,  # Set when --max-cost ended the run early.
        "metrics": summary(results),
        "transcripts": str(folder.relative_to(EVAL.parent)),
        "results": results,
    }
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report["metrics"], indent=2))
    print(f"Wrote {json_path.relative_to(EVAL.parent)} and {folder.relative_to(EVAL.parent)}/")


if __name__ == "__main__":
    main()
