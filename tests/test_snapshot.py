import sqlite3
from contextlib import closing

import pytest

from musicbot.snapshot import before_recording_index


def test_snapshot_before_upgrade(tmp_path):
    path = tmp_path / "musicbot.db"
    copy = tmp_path / "musicbot.before-recordings.db"
    with closing(sqlite3.connect(path)) as src:
        src.executescript("PRAGMA journal_mode=WAL; CREATE TABLE users(id); INSERT INTO users VALUES (7);")
        before_recording_index(str(path))
        assert not copy.stat().st_mode & 0o077
        src.executescript("CREATE TABLE recording_index(id); INSERT INTO users VALUES (9);")
        before_recording_index(str(path))
    with closing(sqlite3.connect(copy)) as dst:
        assert dst.execute("SELECT * FROM users").fetchall() == [(7,)]
        assert dst.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def test_empty_install(tmp_path):
    path = tmp_path / "musicbot.db"
    before_recording_index(str(path))
    assert not list(tmp_path.iterdir())


def test_failed_snapshot_preserves_existing_copy(tmp_path, monkeypatch):
    path = tmp_path / "musicbot.db"
    with closing(sqlite3.connect(path)) as src:
        src.execute("CREATE TABLE users(id)")
    copy = tmp_path / "musicbot.before-recordings.db"
    copy.write_bytes(b"old")

    def fail(*args):
        raise OSError("no space")

    monkeypatch.setattr(type(path), "replace", fail)
    with pytest.raises(OSError):
        before_recording_index(str(path))
    assert copy.read_bytes() == b"old"
    assert set(tmp_path.iterdir()) == {copy, path}
