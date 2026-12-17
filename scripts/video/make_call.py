"""Make the caller's lines of the scripted call (scripts/video/call.yaml) as WAVs for the page.

uv run python scripts/video/make_call.py [--date 2027-01-04]

The voice is synthetic (Kokoro, the caller's voice of scripts/voice_client.py), at 16 kHz mono, as
the page sends what it hears. The WAVs and script.json go to static/script/, which git ignores; the
page plays them with ?script in its address. Make them again after reseeding on another day.
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import yaml

from receptionist.clock import Clock, business_day
from receptionist.store import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
from voice_client import CALLER_VOICE, caller_wav, seconds  # noqa: E402

SCRIPT = Path(__file__).with_name("call.yaml")
OUT = ROOT / "static" / "script"
OPEN_DAY = 6  # In the seed, this business day has no visits.


def spoken(day: date) -> str:
    """As the caller says it: "Monday, January 4th"."""
    suffix = "th" if 11 <= day.day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day.day % 10, "th")
    return f"{day:%A, %B} {day.day}{suffix}"


def steps(script: dict, day: date) -> list[dict]:
    """The steps for the page, with the WAV of each line."""
    out, lines = [], 0
    for step in script["steps"]:
        if step == "end":
            out.append({"end": True})
        elif isinstance(step, dict) and set(step) == {"say"}:
            lines += 1
            out.append({"say": step["say"].format(day=spoken(day)), "wav": f"{lines:02}.wav"})
        elif isinstance(step, dict) and set(step) == {"approve"}:
            out.append({"approve": float(step["approve"])})
        else:
            raise ValueError(f"{SCRIPT.name}: not a step: {step!r}")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--date", type=date.fromisoformat,
                        help=f"the day of the bookings (default: business day {OPEN_DAY} of a seed made today)")
    args = parser.parse_args()
    script = yaml.safe_load(SCRIPT.read_text())
    day = args.date or business_day(Clock().now().date(), OPEN_DAY)
    plan = steps(script, day)

    OUT.mkdir(parents=True, exist_ok=True)
    for old in [*OUT.glob("*.wav"), OUT / "script.json"]:
        old.unlink(missing_ok=True)
    for step in plan:
        if "wav" in step:
            wav = caller_wav(step["say"])
            (OUT / step["wav"]).write_bytes(wav)
            print(f"{step['wav']}  {seconds(wav):4.1f} s  {step['say']}")
    manifest = {"caller": script["caller"], "voice": CALLER_VOICE, "pause": script.get("pause", 1.0), "steps": plan}
    (OUT / "script.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"The bookings are for {spoken(day)} ({day}). Reseed today, or pass --date, if that day is not free.")
    print(f"Written to {OUT.relative_to(ROOT)}/. Open http://localhost:8000/?script and press Play script.")


if __name__ == "__main__":
    main()
