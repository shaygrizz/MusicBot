import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from musicbot import db, recordings, telegram_cache
from musicbot.download import Downloaded
from musicbot.search import fetch, lazy_for

YT = "https://www.youtube.com/watch?v=abcdefghijk"


@pytest.fixture
async def stored(tmp_path, monkeypatch, result):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    await db.init_db()
    meta = result("Track", "Artist", 180, url=YT)
    meta.exact = True
    await recordings.save(YT, "public", meta, meta)
    api = AsyncMock()
    api.get_file.return_value = SimpleNamespace(file_path="music/file.mp3", file_size=5)

    async def transfer(path, destination, timeout):
        destination.write_bytes(b"audio")

    api.download_file.side_effect = transfer
    monkeypatch.setattr(telegram_cache, "_bot", api)
    monkeypatch.setattr(telegram_cache, "probe_duration", lambda p: 180)
    monkeypatch.setattr(fetch, "DOWNLOAD_DIR", tmp_path / "downloads")
    monkeypatch.setattr(fetch, "_fetch_audio", AsyncMock(side_effect=AssertionError("unexpected provider call")))
    return api, meta


@pytest.mark.parametrize("catalog", [False, True])
async def test_restore_shared_by_wave_and_favorites(stored, catalog):
    api, meta = stored
    url = lazy_for("Artist", "Track", 180) if catalog else "https://youtu.be/abcdefghijk?si=mobile"
    meta = replace(meta, exact=False, url=url)
    files = await asyncio.gather(*(fetch.fetch_audio(url, meta) for _ in range(5)))
    assert len({d.workdir for d in files}) == 5
    for d in files:
        assert d.path.read_bytes() == b"audio"
        d.cleanup()
    hit = await fetch.fetch_audio(url, meta)
    assert hit.source == "cache"
    hit.cleanup()
    api.get_file.assert_awaited_once_with("public")
    api.download_file.assert_awaited_once()
    fetch._fetch_audio.assert_not_awaited()


async def test_never_restore_forwarded_audio_or_mismatch(stored):
    api, meta = stored
    lazy = lazy_for("Artist", "Other", 180)
    await db.set_cached("private:1:" + lazy, "private", "Other", "Artist", 180)
    await db.set_cached("audio:" + lazy, "legacy", "Other", "Artist", 180)
    for url, track in (
        (lazy, replace(meta, title="Other")),
        (lazy, meta),
        (YT, replace(meta, duration=90)),
        ("https://example.com/?v=abcdefghijk", meta),
    ):
        assert await telegram_cache.restore(url, track, fetch.DOWNLOAD_DIR) is None
    api.get_file.assert_not_awaited()


@pytest.mark.parametrize("issue", ["invalid", "too large", "incomplete", "wrong duration", "timeout"])
async def test_invalid_copy_falls_through_and_cleans_up(stored, monkeypatch, tmp_path, issue):
    api, meta = stored
    if issue == "invalid":
        api.get_file.side_effect = ValueError()
    elif issue == "too large":
        api.get_file.return_value.file_size = 22_000_000
    elif issue == "incomplete":
        api.get_file.return_value.file_size = 17
    elif issue == "wrong duration":
        monkeypatch.setattr(telegram_cache, "probe_duration", lambda p: 30)
    else:
        api.download_file.side_effect = TimeoutError()
    wd = tmp_path / "other"
    wd.mkdir()
    path = wd / "test.m4a"
    path.write_bytes(b"fallback")
    provider = AsyncMock(return_value=Downloaded(path, None, "Track", "Artist", 180, "other", wd))
    monkeypatch.setattr(fetch, "_fetch_audio", provider)
    d = await fetch.fetch_audio(YT, meta)
    assert d.source == "other"
    d.cleanup()
    provider.assert_awaited_once()
    assert not list(fetch.DOWNLOAD_DIR.glob("*"))


async def test_indexed_file_on_disk_works_even_when_telegram_is_offline(stored, tmp_path):
    from musicbot import audiocache

    api, meta = stored
    wd = tmp_path / "indexed"
    wd.mkdir()
    path = wd / "demo.m4a"
    path.write_bytes(b"audio")
    audiocache.put([YT], Downloaded(path, None, "Track", "Artist", 180, "fixture", wd))
    url = lazy_for("Artist", "Track", 180)
    hit = await fetch.fetch_audio(url, replace(meta, url=url, exact=False))
    assert hit.source == "cache" and hit.path.read_bytes() == b"audio"
    hit.cleanup()
    api.get_file.assert_not_awaited()
    fetch._fetch_audio.assert_not_awaited()


@pytest.mark.parametrize("first", ["telegram", "provider", "failed_provider"])
async def test_slow_telegram_does_not_hold_back_available_audio(stored, tmp_path, monkeypatch, first):
    _, meta = stored
    monkeypatch.setattr(fetch, "youtube_block_left", lambda: 120)
    monkeypatch.setattr(fetch, "RESTORE_HEAD_START", 0.01)
    started = asyncio.Event()
    release = asyncio.Event()

    async def track(source):
        if source == "provider":
            started.set()
            if first == "failed_provider":
                raise RuntimeError("backup unavailable")
        if source != first:
            await release.wait()
        folder = tmp_path / source
        folder.mkdir()
        path = folder / "file.mp3"
        path.write_bytes(b"audio")
        return Downloaded(path, None, "Track", "Artist", 180, source, folder)

    async def recovery(*args):
        await started.wait()
        return await track("telegram")

    async def provider(*args):
        return await track("provider")

    monkeypatch.setattr(telegram_cache, "restore", recovery)
    monkeypatch.setattr(fetch, "_fetch_audio", provider)
    task = asyncio.create_task(fetch.fetch_audio(YT, meta))
    await asyncio.wait_for(started.wait(), timeout=1)
    if first == "failed_provider":
        release.set()
    try:
        result = await asyncio.wait_for(task, timeout=1)
        assert result.source == ("provider" if first == "provider" else "telegram")
        result.cleanup()
    finally:
        release.set()
        await asyncio.gather(*fetch._late_downloads, return_exceptions=True)
    assert not (tmp_path / "provider").exists()
    assert not (tmp_path / "telegram").exists()
