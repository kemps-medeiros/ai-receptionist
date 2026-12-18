"""The arithmetic of the voice measurement, without models or the API."""

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval"))

import run_voice  # noqa: E402


def test_stats_median_and_p90():
    out = run_voice.stats([float(n) for n in range(1, 11)])
    assert out == {"n": 10, "median": 5.5, "p90": 9.1, "min": 1.0, "max": 10.0}
    assert run_voice.stats([])["median"] is None


def test_word_errors_ignore_case_and_punctuation_only():
    out = run_voice.word_errors(["Hi, can I talk to a person?"], ["hi can i talk to a person"])
    assert out["wer"] == 0 and out["reference_words"] == 7
    # Numbers are words as written: "11" for "eleven" is an error.
    assert run_voice.word_errors(["at 11 AM"], ["at eleven a.m."])["substitutions"] == 1


def test_word_errors_are_counted_over_all_lines():
    out = run_voice.word_errors(["one two three", "four"], ["one two three", "five"])
    assert out["wer"] == pytest.approx(1 / 4)


def test_vad_silence_matches_the_browser():
    js = (ROOT / "static" / "index.js").read_text(encoding="utf-8")
    assert int(re.search(r"redemptionMs:\s*(\d+)", js).group(1)) / 1000 == run_voice.VAD_SILENCE_SECONDS
