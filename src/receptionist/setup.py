"""First run: the speech models, with their SHA256 checked, and the database with the synthetic data.

`receptionist setup` downloads only what is missing or does not match its hash, so the second run
downloads nothing. The database is created only when there is none: setup never erases data.
The VAD that runs in the browser is in the repository (static/vendor/vad); setup checks its hashes.
"""

import hashlib
import os
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from receptionist import store
from receptionist.clock import Clock

MODELS_DIR = store.ROOT / "models"
VAD_DIR = store.ROOT / "static" / "vendor" / "vad"
CHUNK = 1 << 20

KOKORO = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
# Pinned to one revision, so the hashes below stay true.
WHISPER_REVISIONS = {
    "small.en": "d1d751a5f8271d482d14ca55d9e2deeebbae577f",
    "base.en": "3d3d5dee26484f91867d81cb899cfcf72b96be6c",
}
WHISPER_HASHES = {
    "small.en": {
        "config.json": "666a9605530ac1f61fa8177f3702b4dacec9966749e42610839fcc32661d5fae",
        "model.bin": "62b2a45b05ee59acb4a5341b33ee35e041395d378d418a18acfe4c9e768ee37a",
        "tokenizer.json": "929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df",
        "vocabulary.txt": "ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf",
    },
    "base.en": {
        "config.json": "f3bc3821e9fc76a27bae538e11ae5b677dcdd352b4600429ce7951d398569aeb",
        "model.bin": "2a166925539a16005f14ff328359f9b9adb9dc4fb631bb3b227526862e93e2ef",
        "tokenizer.json": "929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df",
        "vocabulary.txt": "ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf",
    },
}


class SetupError(RuntimeError):
    """A file does not match its SHA256."""


@dataclass(frozen=True)
class Download:
    path: str  # Inside the models folder
    url: str
    sha256: str


def downloads(whisper_model: str) -> list[Download]:
    """Kokoro and the Whisper model in WHISPER_MODEL, when its hashes are known here."""
    files = [
        Download("kokoro/kokoro-v1.0.onnx", f"{KOKORO}/kokoro-v1.0.onnx",
                 "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5"),
        Download("kokoro/voices-v1.0.bin", f"{KOKORO}/voices-v1.0.bin",
                 "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"),
    ]
    if revision := WHISPER_REVISIONS.get(whisper_model):
        base = f"https://huggingface.co/Systran/faster-whisper-{whisper_model}/resolve/{revision}"
        files += [
            Download(f"whisper/{whisper_model}/{name}", f"{base}/{name}", sha256)
            for name, sha256 in WHISPER_HASHES[whisper_model].items()
        ]
    return files


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(download: Download, models_dir: Path) -> bool:
    """Downloads the file unless it is there with the right hash. True when it downloaded."""
    path = models_dir / download.path
    if path.exists():
        if sha256(path) == download.sha256:
            return False
        print(f"{download.path}: the SHA256 does not match, downloading it again", flush=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    digest = hashlib.sha256()
    print(f"Downloading {download.path}...", flush=True)
    with urllib.request.urlopen(download.url) as response, partial.open("wb") as file:
        while chunk := response.read(CHUNK):
            digest.update(chunk)
            file.write(chunk)
    if digest.hexdigest() != download.sha256:
        partial.unlink()
        raise SetupError(f"{download.path}: the SHA256 of the download does not match, from {download.url}")
    partial.replace(path)
    return True


def check_vad(vad_dir: Path = VAD_DIR) -> None:
    for line in (vad_dir / "SHA256SUMS").read_text().splitlines():
        expected, name = line.split()
        if sha256(vad_dir / name) != expected:
            raise SetupError(f"{vad_dir.name}/{name}: the SHA256 does not match SHA256SUMS")


def create_database(path: Path) -> bool:
    """Creates the database with the synthetic data, only when there is none. True when it did."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(store.connect(path)) as conn:
        store.reset(conn, Clock().now())
    return True


def run(models_dir: Path = MODELS_DIR, db_path: Path = store.DB_PATH, vad_dir: Path = VAD_DIR) -> None:
    whisper_model = os.environ.get("WHISPER_MODEL") or "small.en"
    if whisper_model not in WHISPER_REVISIONS:
        print(f"WHISPER_MODEL={whisper_model} has no SHA256 here: faster-whisper downloads it when it starts, unchecked.")
    files = downloads(whisper_model)
    fetched = sum(fetch(d, models_dir) for d in files)
    print(f"Models: {fetched} downloaded, {len(files) - fetched} already there with the right SHA256.", flush=True)
    check_vad(vad_dir)
    created = create_database(db_path)
    print(f"Database: {'created with the synthetic data' if created else 'already there, kept'}.", flush=True)
