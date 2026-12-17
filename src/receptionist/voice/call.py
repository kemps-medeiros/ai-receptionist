"""One spoken turn: the caller's audio in, the answer out one sentence at a time.

The voice WebSocket and the voice measurement (eval/run_voice.py) both run spoken_turn, so what is
measured is what the caller gets.
"""

import logging
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass

from receptionist.agent import ToolUse
from receptionist.voice.stt import Transcriber
from receptionist.voice.tts import SentenceSplitter, Speaker, split_sentences

# Fills the silence while tools run. It never says that anything was done (RF-07).
WAIT_PHRASE = "Let me check that for you."

log = logging.getLogger(__name__)


class Voice:
    """The two models and the wait phrase, ready before the first call. One per process."""

    def __init__(self, transcriber: Transcriber, speaker: Speaker):
        self.transcriber = transcriber
        self.speaker = speaker
        self.wait_wav = speaker.synthesize(WAIT_PHRASE)

    @classmethod
    def load(cls) -> "Voice":
        return cls(Transcriber(), Speaker())

    def speak(self, text: str, kind: str) -> Iterator[dict]:
        for sentence in split_sentences(text):
            yield {"type": "audio", "kind": kind, "text": sentence, "wav": self.speaker.synthesize(sentence)}


@dataclass
class Timings:
    """Seconds from the start of the turn, when the server has all of the caller's audio.

    None when it did not happen in the turn. The wait phrase is not the answer: first_audio is the
    first sentence of the answer, ready to send (DT-09).
    """

    transcript: float | None = None  # Speech to text done. None when the turn was typed.
    first_text: float | None = None  # The first piece of the answer from the model
    wait_audio: float | None = None
    first_audio: float | None = None
    text_done: float | None = None  # The model has written all of the answer.
    done: float | None = None  # The last sentence is ready to send.


def spoken_turn(
    voice: Voice,
    reply: Callable[[str], Iterable[str | ToolUse]],
    utterance: bytes | str,
    timer: Callable[[], float] = time.perf_counter,
) -> Iterator[dict]:
    """The events of one turn, in the order they are ready.

    utterance is a WAV, or text typed during the call. reply is Agent.reply. The events are
    {"type": "transcript", "text"} for a WAV, then {"type": "text", "text"} for each piece of the
    answer, {"type": "audio", "kind": "answer" or "wait", "text", "wav"} for each sentence, and last
    {"type": "timings", ...Timings}. When there is no speech in the WAV, the transcript is "" and the
    agent is not called.
    """
    start = timer()
    timings = Timings()

    def mark(name: str) -> None:
        if getattr(timings, name) is None:
            setattr(timings, name, round(timer() - start, 3))

    def say(sentences: list[str]) -> Iterator[dict]:
        for sentence in sentences:
            wav = voice.speaker.synthesize(sentence)
            mark("first_audio")
            yield {"type": "audio", "kind": "answer", "text": sentence, "wav": wav}

    if isinstance(utterance, bytes):
        text = voice.transcriber.transcribe(utterance)
        mark("transcript")
        yield {"type": "transcript", "text": text}
    else:
        text = utterance

    if text:
        splitter = SentenceSplitter()
        for piece in reply(text):
            if isinstance(piece, ToolUse):
                # What the model wrote before the call is said now, not after the tools run. If it
                # said something, the caller is not waiting in silence, so there is no wait phrase.
                yield from say(splitter.end())
                if timings.first_audio is None and timings.wait_audio is None:
                    mark("wait_audio")
                    yield {"type": "audio", "kind": "wait", "text": WAIT_PHRASE, "wav": voice.wait_wav}
                continue
            if piece.strip():
                mark("first_text")
            yield {"type": "text", "text": piece}
            yield from say(splitter.add(piece))
        mark("text_done")
        yield from say(splitter.end())

    mark("done")
    log.info("Voice turn, in seconds: %s", ", ".join(f"{k} {v}" for k, v in asdict(timings).items() if v is not None))
    yield {"type": "timings", **asdict(timings)}
