import asyncio
import logging
import sqlite3

from . import db, snapshot
from .bot import main

logging.basicConfig(level=logging.INFO)
try:
    snapshot.before_recording_index(db.DB_PATH)
except (OSError, sqlite3.Error):
    logging.exception("Не удалось сохранить копию SQLite перед добавлением индекса записей")
asyncio.run(main())
