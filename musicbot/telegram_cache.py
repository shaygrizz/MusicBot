"""Recover bot-delivered public audio when the local copy has been evicted."""

import asyncio
import logging
import re
import shutil
import uuid
from pathlib import Path

from aiogram import Bot

from . import audiocache, db
from .download import Downloaded, SearchResult, probe_duration

_bot: Bot | None = None
_MAX_BYTES = 20 * 1024 * 1024
_WATCH = re.compile(r"https://www\.youtube\.com/watch\?v=[a-zA-Z0-9_-]{11}")


def configure(bot: Bot) -> None:
    global _bot
    _bot = bot


async def _lookup(url: str, meta: SearchResult | None):
    # Never read private:* keys or old lazy:* entries that may be user forwards.
    if _WATCH.fullmatch(url):
        cached = await db.get_cached("audio:" + url)
        return (*cached, url) if cached else None
    if not url.startswith("lazy://") or not meta or meta.loose:
        return None
    from . import recordings
    from .search.models import lazy_for

    if url != lazy_for(meta.artist, meta.title, meta.duration):
        return None
    return await recordings.indexed_recording(meta, catalog_key=True)


async def restore(url: str, meta: SearchResult | None, root: Path) -> Downloaded | None:
    bot = _bot
    if bot is None:
        return None
    workdir = None
    try:
        async with asyncio.timeout(0.5):
            cached = await _lookup(url, meta)
        if not cached:
            return None
        file_id, title, artist, duration, origin = cached
        if not duration or (meta and meta.duration and abs(duration - meta.duration) > 3):
            return None
        if origin != url:
            hit = await asyncio.to_thread(audiocache.get, origin, root)
            if hit:
                if hit.duration and abs(hit.duration - duration) <= 3:
                    hit.title, hit.artist = title, artist
                    return hit
                hit.cleanup()
        async with asyncio.timeout(1.5):
            remote = await bot.get_file(file_id)
        suffix = Path(remote.file_path or "").suffix.lower()
        if suffix not in {".mp3", ".m4a"} or not remote.file_size or not 0 < remote.file_size <= _MAX_BYTES:
            return None
        workdir = root / uuid.uuid4().hex
        workdir.mkdir(parents=True)
        path = workdir / ("audio" + suffix)
        await bot.download_file(remote.file_path, destination=path, timeout=6)
        if path.stat().st_size != remote.file_size:
            return None
        seconds = await asyncio.to_thread(probe_duration, path)
        if not seconds or abs(seconds - duration) > 3:
            return None
        result = Downloaded(path, None, title, artist, duration, "Telegram", workdir)
        workdir = None  # The caller now owns this directory.
        return result
    except Exception as exc:
        # Bot API exceptions may contain private file URLs.
        logging.info("Telegram cache miss (%s)", type(exc).__name__)
        return None
    finally:
        if workdir is not None:
            shutil.rmtree(workdir, ignore_errors=True)
