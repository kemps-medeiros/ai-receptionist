"""Text to speech with Kokoro, one sentence at a time, so that the first one plays early."""

import io
import re
import wave
from collections.abc import Iterable, Iterator

import numpy as np
from kokoro_onnx import Kokoro

from receptionist.store import ROOT

MODEL_PATH = ROOT / "models" / "kokoro" / "kokoro-v1.0.onnx"
VOICES_PATH = ROOT / "models" / "kokoro" / "voices-v1.0.bin"
VOICE = "af_heart"

# A word that ends a sentence, with the space after it, or a line break. Without the space it could
# still be the middle of "$89.50".
_SENTENCE_END = re.compile(r"""(\S*[.!?]["'”’)]*)\s+|\n+""")
_ABBREVIATIONS = {"mr.", "mrs.", "ms.", "dr.", "st.", "ave.", "rd.", "blvd.", "apt.", "a.m.", "p.m."}


class Speaker:
    """Loads the model once. Create one per process and reuse it."""

    def __init__(self) -> None:
        for path in (MODEL_PATH, VOICES_PATH):
            if not path.exists():
                raise ValueError(f"the voice model is missing: {path.relative_to(ROOT)}")
        self._kokoro = Kokoro(str(MODEL_PATH), str(VOICES_PATH))

    def synthesize(self, sentence: str) -> bytes:
        """A 16-bit mono WAV."""
        samples, rate = self._kokoro.create(sentence, voice=VOICE, speed=1.0, lang="en-us")
        return _wav(samples, rate)


def split_sentences(pieces: Iterable[str]) -> Iterator[str]:
    """Join streamed text and yield each sentence as soon as it is complete."""
    text = ""
    for piece in pieces:
        text += piece
        start = 0
        for end in _SENTENCE_END.finditer(text):
            if (end[1] or "").lower() in _ABBREVIATIONS:
                continue
            yield from _speakable(text[start : end.end()])
            start = end.end()
        text = text[start:]
    yield from _speakable(text)


def _speakable(text: str) -> Iterator[str]:
    """Nothing when there is no letter or number to say: Kokoro fails on that."""
    if re.search(r"\w", text):
        yield text.strip()


def _wav(samples: np.ndarray, rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(rate)
        file.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return buffer.getvalue()
