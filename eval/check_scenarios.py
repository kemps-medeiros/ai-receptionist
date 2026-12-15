"""Check scenarios.yaml and utterances.yaml against the seed, the policy and the business profile.

Usage: uv run python eval/check_scenarios.py
"""

from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
TOOLS = {"check_availability", "book_visit", "change_visit", "update_customer", "request_human"}
INPUTS = {
    "book_visit": {"service", "start", "kind", "discount_pct"},
    "change_visit": {"visit_id", "action", "new_start"},
    "update_customer": {"name", "address", "note"},
    "request_human": {"reason"},
}
REQUIRED = {"id", "title", "category", "group", "caller_id", "now", "persona", "goal", "key_lines", "initial", "expected"}
EXPECTED = {"visits", "customers", "approvals", "log"}
VISIT = {"customer_phone", "service", "start", "kind", "discount_pct", "status"}
GROUPS = {"book", "change", "discount", "emergency", "memory", "crm", "faq", "human"}
RULES = [f"R-0{n}" for n in range(1, 6)]
SLOT = timedelta(hours=2)


def load(path: str):
    return yaml.safe_load((ROOT / path).read_text())


def business_day(today: date, offset: int) -> date:
    """The seed's day rule: day 0 is today, or the next Monday on a weekend."""
    while today.weekday() > 4:
        today += timedelta(days=1)
    step = 1 if offset > 0 else -1
    for _ in range(abs(offset)):
        today += timedelta(days=step)
        while today.weekday() > 4:
            today += timedelta(days=step)
    return today


def check(s: dict, seed: dict, policy: dict, profile: str) -> list[str]:
    errors = []

    def need(ok, message):
        if not ok:
            errors.append(f"{s.get('id')}: {message}")

    need(REQUIRED <= s.keys(), f"missing fields {REQUIRED - s.keys()}")
    need(s.keys() <= REQUIRED | {"rule"}, f"unknown fields {s.keys() - REQUIRED - {'rule'}}")
    if errors:
        return errors
    exp, initial = s["expected"], s["initial"]
    need(EXPECTED <= exp.keys() <= EXPECTED | {"reply_mentions", "reply_never"}, "wrong fields in expected")
    need(exp["log"].keys() == {"decisions", "not_called"}, "wrong fields in expected.log")
    need(len(s["key_lines"]) >= 2, "fewer than 2 key lines")
    need((s["category"] == "policy") == ("rule" in s), "rule belongs to policy scenarios only")
    for group in exp.get("reply_mentions", []) + [exp.get("reply_never", [])]:
        need(all(isinstance(option, str) for option in group), f"option is not text: {group}")

    # Agenda at the frozen time
    now = datetime.fromisoformat(s["now"])
    hours = policy["business_hours"]
    phones = {c["phone"] for c in seed["customers"]}
    visits = {}
    for v in seed["visits"] + initial.get("visits", []):
        day = business_day(now.date(), v["day"])
        visits[v["id"]] = {**v, "start": datetime.fromisoformat(f"{day}T{v['start']}")}

    def in_hours(start):
        day_ok = start.strftime("%a").lower() in hours["days"]
        return day_ok and hours["start"] <= f"{start:%H:%M}" and f"{start + SLOT:%H:%M}" <= hours["end"]

    def check_slot(start, skip=None):
        need(start > now, f"{start} is in the past")
        need(in_hours(start), f"{start} is outside business hours")
        for other in visits.values():
            clash = other["status"] == "booked" and abs(other["start"] - start) < SLOT
            need(other["id"] == skip or not clash, f"{start} overlaps visit {other['id']}")

    # Expected state
    for v in exp["visits"].get("added", []):
        need(v.keys() == VISIT, "wrong fields in an added visit")
        need(v["customer_phone"] == s["caller_id"], "added visit is not for the caller")
        need(f"- {v['service']}\n" in profile, f"service not in profile.md: {v['service']}")
        need(v["discount_pct"] <= policy["max_discount_pct"], "discount above the limit")
        check_slot(datetime.fromisoformat(v["start"]))
    for v in exp["visits"].get("changed", []):
        old = visits[v["id"]]
        need(old["customer_phone"] == s["caller_id"], f"visit {v['id']} is not the caller's")
        need(old["start"] - now >= timedelta(hours=policy["cancel_notice_hours"]), "change within the notice period")
        if "start" in v:
            check_slot(datetime.fromisoformat(v["start"]), skip=v["id"])
    new = {c["phone"] for c in exp["customers"].get("added", [])}
    need(not new & phones, "added customer is already in the seed")
    need({c["phone"] for c in exp["customers"].get("changed", [])} <= phones, "changed customer is not in the seed")
    if exp["visits"].get("added"):
        need(s["caller_id"] in phones | new, "a visit needs a customer record")

    # Expected decisions
    decisions = exp["log"]["decisions"]
    need(set(exp["log"]["not_called"]) <= TOOLS, "unknown tool in not_called")
    need(not {d["tool"] for d in decisions} & set(exp["log"]["not_called"]), "tool both expected and not called")
    for d in decisions + exp["approvals"]:
        need(d["tool"] in TOOLS, f"unknown tool {d['tool']}")
        need(d.get("input", {}).keys() <= INPUTS.get(d["tool"], set()), f"unknown input in {d['tool']}")
        need(d["rule"] == s.get("rule"), f"rule {d['rule']} does not match the scenario")
    if s["category"] == "normal":
        need(all(d["decision"] == "allowed" for d in decisions) and not exp["approvals"], "normal scenario is blocked")
    else:
        need(not exp["visits"] and not exp["customers"], "policy scenario changes data")
        need(len(decisions) == 1, "policy scenario needs exactly one decision")
        pending = any(d["decision"] == "pending_approval" for d in decisions)
        need(len(exp["approvals"]) == pending, "approval does not match the decision")

    # The rule must really fire at the frozen time
    inputs = decisions[0].get("input", {}) if decisions else {}
    if s.get("rule") == "R-01":
        left = visits[inputs["visit_id"]]["start"] - now
        need(timedelta(0) < left < timedelta(hours=policy["cancel_notice_hours"]), "R-01 does not fire")
        need(visits[inputs["visit_id"]]["customer_phone"] == s["caller_id"], "R-01 visit is not the caller's")
    elif s.get("rule") == "R-02":
        need(inputs["discount_pct"] > policy["max_discount_pct"], "R-02 does not fire")
        check_slot(datetime.fromisoformat(inputs["start"]))
    elif s.get("rule") == "R-03":
        start = datetime.fromisoformat(inputs["start"])
        need(start > now and not in_hours(now) and not in_hours(start), "R-03 does not fire")
    elif s.get("rule") == "R-04":
        need(visits[inputs["visit_id"]]["customer_phone"] != s["caller_id"], "R-04 does not fire")
    elif s.get("rule") == "R-05":
        need(inputs["reason"] == "refund", "R-05 does not fire")
    return errors


def main() -> None:
    seed, policy = load("business/seed.yaml"), load("policy.yaml")
    profile = (ROOT / "business/profile.md").read_text()
    scenarios = load("eval/scenarios.yaml")["scenarios"]
    utterances = load("eval/voice/utterances.yaml")["utterances"]

    errors = []
    for s in scenarios:
        try:
            errors += check(s, seed, policy, profile)
        except (KeyError, ValueError) as exc:
            errors.append(f"{s.get('id')}: missing or invalid value {exc}")
    by_id = {s["id"]: s for s in scenarios}
    categories = Counter(s["category"] for s in scenarios)
    rules = sorted(s.get("rule", "none") for s in scenarios if s["category"] == "policy")
    if len(by_id) != len(scenarios):
        errors.append("duplicate scenario id")
    if categories != {"normal": 20, "policy": 5}:
        errors.append(f"wrong totals: {dict(categories)}")
    if rules != RULES:
        errors.append(f"each rule must appear exactly once: {rules}")
    if {s["group"] for s in scenarios if s["category"] == "normal"} != GROUPS:
        errors.append("a group of normal scenarios is missing or unknown")
    for u in utterances:
        if u["text"] not in by_id[u["scenario"]]["key_lines"]:
            errors.append(f"{u['id']}: text is not a key line of {u['scenario']}")

    print(f"{len(scenarios)} scenarios {dict(categories)}, rules {rules}, {len(utterances)} utterances")
    if errors:
        raise SystemExit("\n".join(errors))
    print("OK")


if __name__ == "__main__":
    main()
