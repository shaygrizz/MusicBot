"""Public Telegram file IDs for verified catalog recordings. No user uploads or raw links."""

import logging
import re
import unicodedata

import aiosqlite

from . import db, download
from .search.models import Outcome

SCHEMA = """
CREATE TABLE IF NOT EXISTS recording_index (
    url TEXT PRIMARY KEY, label TEXT NOT NULL, artist_key TEXT NOT NULL, title_key TEXT NOT NULL,
    duration INTEGER NOT NULL, isrc TEXT NOT NULL, cover TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS recording_label ON recording_index(label);
CREATE INDEX IF NOT EXISTS recording_match ON recording_index(artist_key, title_key, duration);
CREATE INDEX IF NOT EXISTS recording_isrc ON recording_index(isrc) WHERE isrc != '';
"""

PUBLIC = {"ytm", "ytmv", "yt", "top", "sc", "hm", "au", "ia"}


def _key(value: str) -> str:
    # Preserve version names and punctuation inside a title.
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())


def _code(value: str) -> str:
    code = (value or "").upper().replace("-", "")
    return code if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", code) else ""


def _index_row(url, audio, meta):
    """Only results matched to a catalog by the server can become cross-URL shortcuts."""
    if not meta or not meta.exact or meta.source not in PUBLIC or meta.loose:
        return
    if not meta.artist or not meta.title or not meta.duration or not audio.duration:
        return
    if abs(meta.duration - audio.duration) > 3 or audio.source == "favorites":
        return
    artist, title = _key(meta.artist), _key(meta.title)
    if artist != _key(audio.artist) or title != _key(audio.title):
        return
    return url, f"{artist} {title}", artist, title, audio.duration, _code(meta.isrc), meta.thumb_url


async def save(url, file_id, audio, meta=None):
    row = _index_row(url, audio, meta)
    kwargs = {"recording": row} if row else {}
    await db.set_cached(f"audio:{url}", file_id, audio.title, audio.artist, audio.duration, **kwargs)


_SELECT = """SELECT c.file_id,c.title,c.artist,c.duration,r.url,r.cover,r.isrc
    FROM recording_index r JOIN cache c ON c.key='audio:'||r.url WHERE """


async def lookup(meta):
    row = await indexed_recording(meta)
    return row[:4] if row else None


async def indexed_recording(meta, *, catalog_key=False):
    """Return the file ID and original URL of an unambiguous public catalog match."""
    if (
        not meta
        or not (meta.exact or meta.verified or catalog_key)
        or meta.loose
        or not meta.artist
        or not meta.duration
    ):
        return None
    code = _code(meta.isrc)
    async with aiosqlite.connect(db.DB_PATH) as conn:
        cur = await conn.execute(
            _SELECT + "r.artist_key=? AND r.title_key=? AND r.duration BETWEEN ? AND ? "
            "AND (?='' OR r.isrc='' OR r.isrc=?) ORDER BY (r.isrc=? AND r.isrc!='') DESC, abs(r.duration-?) LIMIT 10",
            (
                _key(meta.artist),
                _key(meta.title),
                meta.duration - 2,
                meta.duration + 2,
                code,
                code,
                code,
                meta.duration,
            ),
        )
        rows = await cur.fetchall()
    if not rows or len(rows) == 10 or len({r[6] for r in rows if r[6]}) > 1:
        return None
    return rows[0][:5]


async def quick(query: str):
    """Exact artist + title only. Ambiguous recordings go through normal search."""
    label = _key(query)
    if " " not in label:
        return None
    try:
        async with aiosqlite.connect(db.DB_PATH, timeout=0.15) as conn:
            cur = await conn.execute(_SELECT + "r.label=? ORDER BY r.rowid DESC LIMIT 10", (label,))
            rows = await cur.fetchall()
    except aiosqlite.Error:
        logging.debug("recording index unavailable")
        return None
    if not rows or len(rows) == 10 or len({row[6] for row in rows if row[6]}) > 1:
        return None
    _, title, artist, duration, url, cover, code = rows[0]
    if any((_key(r[1]), _key(r[2])) != (_key(title), _key(artist)) or abs(r[3] - duration) > 2 for r in rows):
        return None
    track = download.SearchResult(
        "stored", title, artist, duration, url, cover, "top", verified=True, exact=True, isrc=code
    )
    return Outcome([track], query=query)
