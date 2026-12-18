"""The voice measurement (RF-19, DT-09): latency and word error rate on synthetic speech.

Usage: uv run python eval/run_voice.py [--model claude-haiku-5-5] [--only V-01 V-05] [--max-cost 0.25]

Each line of voice/utterances.yaml is spoken by Kokoro in the caller's voice (am_puck, not the
receptionist's), at 16 kHz mono as the browser sends it, and goes through spoken_turn, the function
the voice WebSocket runs, as the first turn of its scenario: the scenario's database, caller ID and
frozen clock. Measured on the server, from when it has all of the caller's audio:

- the first sentence of the answer ready as a WAV, not the wait phrase (DT-06), median and p90;
- the published total adds the VAD's end-of-speech wait set in static/index.js (1.2 s). That wait is
  added, not measured in a browser. Network and playback are not counted;
- the word error rate of the transcript against the line (jiwer, after the normalization below).

Writes eval/results/<date>-voice.json (-2, -3... so no run is overwritten).
"""

import argparse
import json
import os
import platform
import statistics
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

import anthropic
import jiwer
import numpy as np
import yaml
from dotenv import load_dotenv

from receptionist import policy, store
from receptionist.agent import DEFAULT_MODEL, MODELS, Agent
from receptionist.clock import Clock
from receptionist.tools import Context
from receptionist.voice.call import Voice, spoken_turn
from receptionist.voice.stt import COMPUTE_TYPES
from receptionist.voice.tts import Speaker
from run_eval import RESULTS, log_rows, setup, usage_dict

EVAL = Path(__file__).resolve().parent
sys.path.insert(0, str(EVAL.parent / "scripts"))
from voice_client import CALLER_VOICE, RATE, caller_wav, seconds  # noqa: E402

# The VAD in the browser ends the utterance after this much silence (redemptionMs in static/index.js).
VAD_SILENCE_SECONDS = 1.2
TARGET_SECONDS = 2.0  # PRD §2.2: median from the end of the caller's speech.

# Case, punctuation and spacing are not errors. Nothing else is changed: "11 AM" and "eleven a.m."
# are different words.
NORMALIZE = jiwer.Compose([
    jiwer.ToLowerCase(),
    jiwer.RemovePunctuation(),
    jiwer.RemoveMultipleSpaces(),
    jiwer.Strip(),
    jiwer.ReduceToListOfListOfWords(),
])
NORMALIZATION = "lower case, punctuation removed (apostrophes too), spaces collapsed; numbers as written"


def stats(values: list[float]) -> dict:
    """n, median, p90 (linear interpolation, numpy.percentile), min and max, in seconds to 3 places."""
    if not values:
        return {"n": 0, "median": None, "p90": None, "min": None, "max": None}
    return {
        "n": len(values),
        "median": round(statistics.median(values), 3),
        "p90": round(float(np.percentile(values, 90)), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


def word_errors(references: list[str], hypotheses: list[str]) -> dict:
    """The corpus WER (all errors / all reference words) and its parts."""
    out = jiwer.process_words(references, hypotheses, reference_transform=NORMALIZE, hypothesis_transform=NORMALIZE)
    return {
        "wer": round(out.wer, 4),
        "reference_words": out.hits + out.substitutions + out.deletions,
        "substitutions": out.substitutions,
        "deletions": out.deletions,
        "insertions": out.insertions,
    }


def output_path(day: str) -> Path:
    name, n = f"{day}-voice", 1
    while (RESULTS / f"{name}.json").exists():
        n += 1
        name = f"{day}-voice-{n}"
    return RESULTS / f"{name}.json"


def cpu_name() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine()


def turn(client, model: str, voice: Voice, scenario: dict, wav: bytes, db: Path) -> dict:
    """The first turn of the scenario, spoken."""
    conn, clock = setup(scenario, db)
    with closing(conn):
        session_id = store.start_session(conn, scenario["caller_id"], "voice", clock.now())
        agent = Agent(client, model, Context.for_session(conn, clock, policy.load(), session_id))
        events, error = [], None
        try:
            events = list(spoken_turn(voice, agent.reply, wav))
        except anthropic.APIError as exc:
            error = f"{type(exc).__name__}: {exc}"
        timings = next((e for e in events if e["type"] == "timings"), {})
        return {
            "transcript": next((e["text"] for e in events if e["type"] == "transcript"), None),
            "answer": "".join(e["text"] for e in events if e["type"] == "text").strip(),
            "audio": [{"kind": e["kind"], "text": e["text"], "seconds": round(seconds(e["wav"]), 2)}
                      for e in events if e["type"] == "audio"],
            "tools": [row["tool"] for row in log_rows(conn, session_id)],
            "timings": {k: v for k, v in timings.items() if k != "type"},
            "error": error,
            "agent_usage": usage_dict(agent.usage),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--model", choices=MODELS, default=DEFAULT_MODEL,
        help="the receptionist's model; the default is the one chosen by measurement, not RECEPTIONIST_MODEL",
    )
    parser.add_argument("--only", nargs="+", metavar="ID", help="utterance IDs, e.g. V-01 V-05")
    parser.add_argument(
        "--max-cost", type=float, metavar="USD",
        help="stop before an utterance that could pass this total, judged by the costliest one so far",
    )
    args = parser.parse_args()

    load_dotenv(store.ROOT / ".env")
    os.environ.pop("GOOGLE_CALENDAR_ID", None)  # The measurement uses SQLite only.
    model = args.model
    utterances = yaml.safe_load((EVAL / "voice" / "utterances.yaml").read_text(encoding="utf-8"))["utterances"]
    if args.only:
        utterances = [u for u in utterances if u["id"] in set(args.only)]
    scenarios = {s["id"]: s for s in yaml.safe_load((EVAL / "scenarios.yaml").read_text(encoding="utf-8"))["scenarios"]}

    started = Clock().now()  # The date of the run, for the file name and the report (G-05).
    print("Loading the models and making the caller's audio...")
    voice = Voice.load()
    caller = Speaker(CALLER_VOICE)
    wavs = {u["id"]: caller_wav(u["text"], caller) for u in utterances}
    # The first transcription is slower than the rest; a server has done one before its first call.
    voice.transcriber.transcribe(caller_wav("Hello, this is a test.", caller))

    client = anthropic.Anthropic()
    results, costs, stopped = [], [], None
    with tempfile.TemporaryDirectory() as tmp:
        for u in utterances:
            if args.max_cost is not None and costs and sum(costs) + max(costs) > args.max_cost:
                stopped = u["id"]
                print(f"Stopped before {stopped}: US$ {sum(costs):.4f} spent, cap US$ {args.max_cost}")
                break
            t0 = time.perf_counter()
            run = turn(client, model, voice, scenarios[u["scenario"]], wavs[u["id"]], Path(tmp) / f"{u['id']}.db")
            server = run["timings"].get("first_audio")
            result = {
                "id": u["id"],
                "scenario": u["scenario"],
                "reference": u["text"],
                "speech_seconds": round(seconds(wavs[u["id"]]), 2),
                **run,
                "wer": round(jiwer.wer(u["text"], run["transcript"] or "", reference_transform=NORMALIZE,
                                       hypothesis_transform=NORMALIZE), 4),
                "first_audio_with_vad": None if server is None else round(server + VAD_SILENCE_SECONDS, 3),
                "wall_seconds": round(time.perf_counter() - t0, 2),
            }
            results.append(result)
            costs.append(run["agent_usage"]["cost_usd"])
            print(f"{u['id']} STT {run['timings'].get('transcript')} s, first audio {server} s, "
                  f"WER {result['wer']}, US$ {costs[-1]:.4f}{'  ERROR ' + run['error'] if run['error'] else ''}")
            print(f"    heard: {run['transcript']}")

    server_times = [r["timings"]["first_audio"] for r in results if r["timings"].get("first_audio") is not None]
    totals = [t + VAD_SILENCE_SECONDS for t in server_times]
    with_wait = [r["id"] for r in results if any(a["kind"] == "wait" for a in r["audio"])]
    agent_cost = sum(costs)
    metrics = {
        "first_audio_from_end_of_speech": {**stats(totals), "vad_silence_seconds": VAD_SILENCE_SECONDS},
        "first_audio_server": stats(server_times),
        "transcript_server": stats([r["timings"]["transcript"] for r in results if r["timings"].get("transcript") is not None]),
        "target_median_seconds": TARGET_SECONDS,
        "target_met": bool(totals) and statistics.median(totals) <= TARGET_SECONDS,
        "no_answer_audio": [r["id"] for r in results if r["timings"].get("first_audio") is None],
        "wait_phrase_played": with_wait,
        "stt": word_errors([r["reference"] for r in results], [r["transcript"] or "" for r in results]),
        "errors": sum(1 for r in results if r["error"]),
        "agent_cost_usd": round(agent_cost, 6),
    }
    report = {
        "date": started.isoformat(),
        "model": model,
        "utterances": len(results),
        "only": sorted(u["id"] for u in utterances) if args.only else None,
        "stopped_before": stopped,
        "speech": f"synthetic: Kokoro {CALLER_VOICE}, {RATE} Hz mono 16-bit, as the browser sends",
        "measured": "server-side, from when the server has all of the caller's audio; network and playback not counted",
        "wer_normalization": NORMALIZATION,
        "environment": {
            "cpu": cpu_name(),
            "whisper_model": os.environ.get("WHISPER_MODEL") or "small.en",
            "whisper_device": os.environ.get("WHISPER_DEVICE") or "cpu",
            "whisper_compute_type": COMPUTE_TYPES[os.environ.get("WHISPER_DEVICE") or "cpu"],
            "whisper_threads": int(os.environ.get("WHISPER_THREADS") or 4),
        },
        "metrics": metrics,
        "results": results,
    }
    path = output_path(started.date().isoformat())
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(metrics, indent=2))
    print(f"Wrote {path.relative_to(EVAL.parent)}")


if __name__ == "__main__":
    main()
