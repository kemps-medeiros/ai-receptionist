"""A spoken turn sends each sentence as soon as it is ready, and the wait phrase at most once."""

import itertools

from receptionist.agent import ToolUse
from receptionist.voice.call import WAIT_PHRASE, Voice, spoken_turn
from receptionist.voice.tts import split_sentences


class FakeTranscriber:
    def __init__(self, text):
        self.text = text

    def transcribe(self, wav):
        return self.text


class FakeSpeaker:
    def synthesize(self, sentence):
        return f"wav of {sentence}".encode()


def voice(heard="Is Thursday free?"):
    return Voice(FakeTranscriber(heard), FakeSpeaker())


def replies(*pieces):
    """A stand-in for Agent.reply that records what it was asked."""
    asked = []

    def reply(text):
        asked.append(text)
        yield from pieces

    return reply, asked


def run(voice, reply, utterance=b"RIFF"):
    timer = itertools.count().__next__  # Each reading of the time is one second later.
    return list(spoken_turn(voice, reply, utterance, timer))


def kinds(events):
    return [(e["type"], e.get("kind")) for e in events if e["type"] in ("text", "audio")]


def test_the_first_sentence_is_spoken_before_the_model_finishes():
    reply, asked = replies("Yes, Thursday ", "is open. I can ", "book 10 AM.")
    events = run(voice(), reply)
    assert events[0] == {"type": "transcript", "text": "Is Thursday free?"}
    assert asked == ["Is Thursday free?"]
    assert kinds(events) == [("text", None), ("text", None), ("audio", "answer"), ("text", None), ("audio", "answer")]
    assert [e["text"] for e in events if e["type"] == "audio"] == ["Yes, Thursday is open.", "I can book 10 AM."]
    timings = events[-1]
    assert timings["type"] == "timings" and timings["wait_audio"] is None
    assert timings["transcript"] < timings["first_text"] < timings["first_audio"] < timings["text_done"] < timings["done"]


def test_the_wait_phrase_is_said_once_and_is_not_the_answer():
    reply, _ = replies(ToolUse(("check_availability",)), ToolUse(("book_visit",)), "Booked for 10 AM.")
    events = run(voice(), reply)
    audio = [(e["kind"], e["text"], e["wav"]) for e in events if e["type"] == "audio"]
    assert audio == [("wait", WAIT_PHRASE, b"wav of " + WAIT_PHRASE.encode()), ("answer", "Booked for 10 AM.", b"wav of Booked for 10 AM.")]
    timings = events[-1]
    assert timings["wait_audio"] < timings["first_text"] < timings["first_audio"]


def test_what_the_model_said_before_a_tool_call_is_spoken_then_and_replaces_the_wait_phrase():
    reply, _ = replies("One moment", ToolUse(("check_availability",)), " ", "Thursday is open.")
    events = run(voice(), reply)
    assert [(e["kind"], e["text"]) for e in events if e["type"] == "audio"] == [("answer", "One moment"), ("answer", "Thursday is open.")]
    assert events[-1]["wait_audio"] is None


def test_silence_does_not_reach_the_agent():
    reply, asked = replies("Hello.")
    events = run(voice(heard=""), reply)
    assert asked == []
    assert [e["type"] for e in events] == ["transcript", "timings"]
    assert events[0]["text"] == "" and events[-1]["first_audio"] is None


def test_typed_text_is_answered_without_speech_to_text():
    reply, asked = replies("Sure.")
    events = run(voice(heard="never heard"), reply, utterance="Can you text me?")
    assert asked == ["Can you text me?"]
    assert events[0]["type"] == "text" and events[-1]["transcript"] is None


def test_sentences_are_not_split_inside_prices_or_titles():
    assert split_sentences("It's $89.50 with Dr. Lee. See you!\nBye") == ["It's $89.50 with Dr. Lee.", "See you!", "Bye"]
