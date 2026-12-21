"""One local, verified SQLite copy before adding the recording index."""

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile


def before_recording_index(filename: str) -> None:
    path = Path(filename)
    if not path.is_file() or not path.stat().st_size:
        return
    target = path.with_suffix(".before-recordings.db")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        tables = {row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "users" not in tables or "recording_index" in tables:
            return
        with NamedTemporaryFile(dir=path.parent, suffix=".db", delete=False) as handle:
            tmp = Path(handle.name)
        try:
            with closing(sqlite3.connect(tmp)) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise sqlite3.DatabaseError("SQLite snapshot did not pass integrity_check")
            tmp.replace(target)
            logging.info("SQLite snapshot verified: %s (%d bytes)", target.name, target.stat().st_size)
        finally:
            tmp.unlink(missing_ok=True)
