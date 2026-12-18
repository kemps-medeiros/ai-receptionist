import hashlib
import sqlite3

import pytest

from receptionist import setup


def _source(tmp_path, content: bytes) -> setup.Download:
    source = tmp_path / "source.bin"
    source.write_bytes(content)
    return setup.Download("kokoro/model.bin", source.as_uri(), hashlib.sha256(content).hexdigest())


def test_downloads_once_with_the_hash_checked(tmp_path):
    download = _source(tmp_path, b"weights")
    models = tmp_path / "models"
    assert setup.fetch(download, models)
    assert (models / "kokoro/model.bin").read_bytes() == b"weights"
    (tmp_path / "source.bin").unlink()  # A second download would fail now.
    assert not setup.fetch(download, models)


def test_a_wrong_hash_leaves_no_file(tmp_path):
    download = setup.Download("kokoro/model.bin", _source(tmp_path, b"weights").url, "0" * 64)
    with pytest.raises(setup.SetupError):
        setup.fetch(download, tmp_path / "models")
    assert not list((tmp_path / "models/kokoro").iterdir())


def test_a_damaged_file_is_downloaded_again(tmp_path):
    download = _source(tmp_path, b"weights")
    path = tmp_path / "models/kokoro/model.bin"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"cut sho")
    assert setup.fetch(download, tmp_path / "models")
    assert path.read_bytes() == b"weights"


def test_the_whisper_files_follow_whisper_model():
    paths = [d.path for d in setup.downloads("base.en")]
    assert "whisper/base.en/model.bin" in paths and "kokoro/kokoro-v1.0.onnx" in paths
    assert all(d.url.startswith("https://") and len(d.sha256) == 64 for d in setup.downloads("small.en"))
    assert not [d for d in setup.downloads("medium.en") if d.path.startswith("whisper/")]


def test_the_database_is_created_once(tmp_path):
    db = tmp_path / "data/receptionist.db"
    assert setup.create_database(db)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM customers")
    assert not setup.create_database(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 0  # Kept, not seeded again


def test_the_vendored_vad_matches_its_hashes(tmp_path):
    setup.check_vad()
    (tmp_path / "a.js").write_text("x")
    (tmp_path / "SHA256SUMS").write_text(f"{'0' * 64}  a.js\n")
    with pytest.raises(setup.SetupError):
        setup.check_vad(tmp_path)
