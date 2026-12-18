"""Speech to text with faster-whisper, on the CPU or on an NVIDIA GPU."""

import ctypes
import importlib.util
import io
import os
from pathlib import Path

import av
from faster_whisper import WhisperModel
from faster_whisper.audio import decode_audio
from faster_whisper.vad import VadOptions, get_speech_timestamps

from receptionist.store import ROOT

MODELS_DIR = ROOT / "models" / "whisper"
COMPUTE_TYPES = {"cpu": "int8", "cuda": "int8_float16"}
SPEECH_THRESHOLD = 0.3  # The default, 0.5, misses quiet speech.


class NotAudio(ValueError):
    """What was received is not an audio file."""


class Transcriber:
    """Loads the model once. Create one per process and reuse it."""

    def __init__(self) -> None:
        device = os.environ.get("WHISPER_DEVICE") or "cpu"
        if device not in COMPUTE_TYPES:
            raise ValueError(f"set WHISPER_DEVICE to one of: {', '.join(COMPUTE_TYPES)}")
        if device == "cuda":
            _load_cuda_libraries()
        name = os.environ.get("WHISPER_MODEL") or "small.en"
        # `receptionist setup` puts the models it knows in models/whisper/<name>, with their SHA256
        # checked. Any other one, faster-whisper downloads the first time.
        local = MODELS_DIR / name
        self._model = WhisperModel(
            str(local) if (local / "model.bin").exists() else name,
            device=device,
            compute_type=COMPUTE_TYPES[device],
            cpu_threads=int(os.environ.get("WHISPER_THREADS") or 4),
            download_root=str(MODELS_DIR),
        )

    def transcribe(self, wav: bytes) -> str:
        """The text of one utterance, or "" when there is no speech in it."""
        try:
            audio = decode_audio(io.BytesIO(wav))
        except av.FFmpegError as error:
            raise NotAudio(str(error)) from error
        # Whisper hears "You" in two seconds of silence, so check first. Its own vad_filter also cuts
        # the audio, and that lost words in recordings of a real voice.
        if not get_speech_timestamps(audio, VadOptions(threshold=SPEECH_THRESHOLD)):
            return ""
        segments, _ = self._model.transcribe(audio, language="en")
        return " ".join(segment.text.strip() for segment in segments)


def _load_cuda_libraries() -> None:
    """Load cuBLAS and cuDNN from their Python packages, where ctranslate2 does not look.

    They are about 1.2 GB, so they are not in pyproject.toml.
    """
    for package, pattern in (("cublas", "libcublas*.so.12"), ("cudnn", "libcudnn*.so.9")):
        try:
            spec = importlib.util.find_spec(f"nvidia.{package}")
        except ModuleNotFoundError:  # There is no nvidia package at all.
            spec = None
        folders = spec.submodule_search_locations if spec else []
        pending = [path for folder in folders for path in Path(folder, "lib").glob(pattern)]
        if not pending:
            raise ValueError(
                "WHISPER_DEVICE=cuda needs two more packages: "
                'uv run --with nvidia-cublas-cu12 --with "nvidia-cudnn-cu12==9.*" receptionist ...'
            )
        # They depend on each other in no fixed order: go around until all are loaded.
        while pending:
            failed = []
            for path in pending:
                try:
                    ctypes.CDLL(str(path), mode=ctypes.RTLD_GLOBAL)
                except OSError as error:
                    failed.append(path)
                    last_error = error
            if len(failed) == len(pending):
                raise last_error
            pending = failed
