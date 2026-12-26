import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import requests
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendAudio

from musicbot import audiocache, bot, db, favorites
from musicbot.download import Downloaded, chain, fallbacks, media, youtube
from musicbot.search import engine, fetch


def track(wd, name="audio.mp3"):
    wd.mkdir(exist_ok=True, parents=True)
    path = wd / name
    path.write_bytes(b"music")
    return Downloaded(path, None, "Song", "Artist", 200, "test", wd)


async def test_one_transfer_independent_files_even_without_cache(tmp_path, monkeypatch, result):
    monkeypatch.setattr(fetch, "DOWNLOAD_DIR", tmp_path / "downloads")
    monkeypatch.setattr(audiocache, "MAX_BYTES", 0)
    meta = result("Song", "Artist", 200)
    started, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def download(url, meta):
        calls.append(url)
        started.set()
        await resume.wait()
        return track(tmp_path / "original")

    monkeypatch.setattr(fetch, "_fetch_audio", download)
    tasks = [asyncio.create_task(fetch.fetch_audio(meta.url, meta)) for _ in range(8)]
    await asyncio.wait_for(started.wait(), 3)
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    resume.set()
    files = await asyncio.gather(*tasks[1:])
    assert calls == [meta.url]
    assert len({d.path for d in files}) == 7
    for d in files:
        assert d.path.read_bytes() == b"music"
        d.cleanup()
    assert not fetch._inflight and not (tmp_path / "original").exists()


async def test_failed_transfer_can_be_retried_and_damaged_cache_repaired(tmp_path, monkeypatch, result):
    monkeypatch.setattr(fetch, "DOWNLOAD_DIR", tmp_path / "downloads")
    meta = result("Song", "Artist", 200)
    mock = AsyncMock(side_effect=[RuntimeError("offline"), track(tmp_path / "first"), track(tmp_path / "second")])
    monkeypatch.setattr(fetch, "_fetch_audio", mock)
    with pytest.raises(RuntimeError, match="offline"):
        await fetch.fetch_audio(meta.url, meta)
    (await fetch.fetch_audio(meta.url, meta)).cleanup()
    audiocache.path_for(meta.url).write_bytes(b"x")
    (await fetch.fetch_audio(meta.url, meta)).cleanup()
    hit = await fetch.fetch_audio(meta.url, meta)
    assert hit.source == "cache" and hit.path.read_bytes() == b"music"
    assert mock.await_count == 3
    hit.cleanup()


async def test_resolve_error_does_not_skip_backup(tmp_path, monkeypatch, result):
    meta = result("Song", "Artist", 200, url="lazy://test")
    monkeypatch.setattr(fetch, "resolve", AsyncMock(side_effect=TimeoutError()))
    mock = AsyncMock(return_value=track(tmp_path / "fallback"))
    monkeypatch.setattr(fetch, "download", mock)
    monkeypatch.setattr(fetch, "probe_duration", lambda _: 200)
    d = await fetch._fetch_audio(meta.url, meta)
    assert mock.await_args.args[0] == "title://"
    d.cleanup()


async def test_fast_lookup_does_not_dispatch_unused_requests(monkeypatch):
    calls = []

    async def fake(fn, *args):
        calls.append(fn)
        return []

    monkeypatch.setattr(engine, "safe_call", fake)
    await engine._search_impl("Artist Song", 10, False, True)
    assert not set(calls).intersection(
        {engine.search_audius, engine.search_soundcloud, engine.search_hitmo, engine.search_youtube}
    )
    assert calls.count(engine.search_ytm) == 1


def test_first_verified_file_wins_and_late_file_is_removed(tmp_path, monkeypatch, result):
    monkeypatch.setattr(chain, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(chain, "FALLBACK_DELAY", 0.01)
    monkeypatch.setattr(chain, "probe_duration", lambda p: 200)
    monkeypatch.setattr(chain, "leading_silence", lambda p: 0)
    release, cleaned = threading.Event(), threading.Event()
    real_discard = chain._discard_late

    def discard(job):
        real_discard(job)
        cleaned.set()

    monkeypatch.setattr(chain, "_discard_late", discard)

    def slow(wd):
        assert release.wait(3)
        return track(wd, "slow.mp3").path, {}

    def fast(wd):
        return track(wd, "fast.mp3").path, {}

    try:
        d = chain._by_title(
            [("slow", slow, False), ("fast", fast, False)], "audio", result("Song", "Artist", 200), None
        )
        assert d.path.name == "fast.mp3"
        d.cleanup()
    finally:
        release.set()
    assert cleaned.wait(3)
    assert not list(tmp_path.iterdir())


def test_soundcloud_preview_does_not_hide_next_full_result(tmp_path, monkeypatch, result):
    monkeypatch.setattr(fallbacks, "_sc_candidates", lambda *args: ["preview", "full"])
    monkeypatch.setattr(fallbacks, "ytdlp_run", lambda link, kind, wd, *args: (track(wd, link + ".mp3").path, {}))
    monkeypatch.setattr(fallbacks, "probe_duration", lambda p: 30 if p.stem == "preview" else 200)
    monkeypatch.setattr(fallbacks, "leading_silence", lambda p: 0)
    path, _ = fallbacks._soundcloud("Artist Song", "audio", tmp_path, result("Song", "Artist", 200))
    assert path.name == "full.mp3" and not (tmp_path / "sc-0").exists()


def response(status, bounds, body):
    r = requests.Response()
    r.status_code = status
    r.headers["Content-Range"] = bounds
    r._content = body
    r._content_consumed = True
    return r


@pytest.mark.parametrize("status,bounds", [(200, ""), (206, "bytes 1-3/10"), (206, "bytes 0-2/99"), (403, "")])
def test_ranges_reject_full_response_wrong_offset_and_permanent_error(monkeypatch, status, bounds):
    calls = []

    def get(*args, **kwargs):
        calls.append(args)
        return response(status, bounds, b"abc")

    monkeypatch.setattr(youtube.net.session, "get", get)
    with pytest.raises(RuntimeError):
        youtube._fetch_range("https://example.org/file", {}, 0, 2, 10)
    assert len(calls) == 1


def test_parallel_ranges_reassemble_exact_file(tmp_path, monkeypatch):
    audio = bytes(range(251))

    def get(url, headers, **kwargs):
        a, b = map(int, headers["Range"].split("=")[1].split("-"))
        return response(206, f"bytes {a}-{b}/{len(audio)}", audio[a : b + 1])

    monkeypatch.setattr(youtube.net.session, "get", get)
    monkeypatch.setattr(
        youtube, "_yt_info", lambda url: dict(url="audio", id="id", ext="mp3", protocol="https", filesize=len(audio))
    )
    path, _ = youtube.fast_audio("url", tmp_path)
    assert path.read_bytes() == audio


def test_invalid_audio_is_not_accepted(monkeypatch, tmp_path):
    monkeypatch.setattr(media.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1, stderr="invalid"))
    with pytest.raises(RuntimeError, match="ffmpeg"):
        media.leading_silence(tmp_path / "broken.mp3")


def test_oversized_audio_recoded_only_when_needed(tmp_path, monkeypatch):
    monkeypatch.setattr(chain, "MAX_SIZE", 3000000)
    monkeypatch.setattr(chain, "leading_silence", lambda _: 0)
    monkeypatch.setattr(chain, "probe_duration", lambda _: 200)
    path = track(tmp_path).path
    calls = []

    def convert(p, rate):
        calls.append(rate)
        p.write_bytes(b"small")
        return p

    monkeypatch.setattr(chain, "to_mp3", convert)
    chain._finish(path, {}, "audio", None, tmp_path)
    assert not calls
    path.write_bytes(b"x" * 3000001)
    chain._finish(path, {}, "audio", None, tmp_path)
    assert calls == [112]


async def test_expired_telegram_id_recovers_and_updates_cache(tmp_path, monkeypatch, result):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    await db.init_db()
    meta = result("Song", "Artist", 200)
    await db.set_cached("audio:" + meta.url, "stale", "Song", "Artist", 200)
    stale = TelegramBadRequest(
        SendAudio(chat_id=1, audio="stale"), "Bad Request: wrong file identifier/HTTP URL specified"
    )
    api = SimpleNamespace(
        send_audio=AsyncMock(side_effect=[stale, SimpleNamespace(audio=SimpleNamespace(file_id="valid"))])
    )
    load = AsyncMock(return_value=track(tmp_path / "fresh"))
    monkeypatch.setattr(favorites.search, "fetch_audio", load)
    monkeypatch.setattr(bot, "allowed", lambda _: True)
    token = await db.save_button("track", [meta.url, None])
    msg = SimpleNamespace(chat=SimpleNamespace(id=1), answer=AsyncMock())
    cb = SimpleNamespace(data=f"dl:a:{token}", message=msg, from_user=SimpleNamespace(id=1), answer=AsyncMock())
    await bot.on_download(cb, api)
    assert api.send_audio.await_count == 2 and load.await_count == 1
    assert (await db.get_cached("audio:" + meta.url))[0] == "valid"
    assert not (tmp_path / "fresh").exists()
    msg.answer.assert_not_awaited()
    await bot._schedule_prefetch([meta])
    assert not bot._prefetching


async def test_blocked_youtube_skips_speculative_search(monkeypatch, result):
    monkeypatch.setattr(db, "cached_audio_urls", AsyncMock(return_value=set()))
    monkeypatch.setattr(bot.download, "youtube_block_left", lambda: 90)
    await bot._schedule_prefetch([result("song", url="lazy://demo"), result("track", url="https://youtu.be/123")])
    assert not bot._prefetching


def test_direct_link_can_find_backup_by_title(tmp_path, monkeypatch):
    details = {"videoId": "abcdefghijk", "title": "Song", "artists": [{"name": "Artist"}], "length": "3:20"}
    ytm = SimpleNamespace(get_watch_playlist=lambda **kwargs: {"tracks": [details]})
    monkeypatch.setattr(fallbacks, "get_ytm", lambda: ytm)
    monkeypatch.setattr(fallbacks, "youtube_block_left", lambda: 0)
    monkeypatch.setattr(fallbacks, "probe_duration", lambda _: 200)
    monkeypatch.setattr(fallbacks, "_hitmo_by_title", lambda meta, wd: (track(wd).path, {}))
    choices = list(fallbacks.title_fallbacks("https://youtu.be/abcdefghijk", "audio", None))
    assert [name for name, _, _ in choices] == ["hitmo", "soundcloud", "audius", "dydki"]
    _, info = choices[0][1](tmp_path)
    assert (info["artist"], info["track"], info["duration"]) == ("Artist", "Song", 200)
    monkeypatch.setattr(fallbacks, "probe_duration", lambda _: 30)
    with pytest.raises(RuntimeError, match="длительность"):
        choices[0][1](tmp_path)


async def test_mobile_link_reuses_search_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "DOWNLOAD_DIR", tmp_path / "work")
    url = "https://www.youtube.com/watch?v=abcdefghijk"
    audiocache.put([url], track(tmp_path / "first"))
    monkeypatch.setattr(fetch, "_fetch_audio", AsyncMock(side_effect=AssertionError("cache miss")))
    d = await fetch.fetch_audio("https://youtu.be/abcdefghijk?si=123", None)
    assert d.source == "cache" and d.path.read_bytes() == b"music"
    d.cleanup()
    unrelated = "https://example.com/watch?v=abcdefghijk"
    assert fetch.audio_url(unrelated) == unrelated


async def test_chat_uses_file_id_before_download(monkeypatch, tmp_path, result):
    import time

    from aiohttp.test_utils import TestClient, TestServer
    from test_auth import TOKEN, init_data

    from musicbot.web import app as webapp

    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "app.db"))
    await db.init_db()
    r = result("Song", "Artist", 200)
    monkeypatch.setattr(webapp, "versions", {"abc": (42, time.time(), r)})
    monkeypatch.setattr(webapp, "_get_file", AsyncMock(side_effect=AssertionError("cache miss")))
    await db.set_cached("audio:" + r.url, "known", "Song", "Artist", 200)
    api = SimpleNamespace(send_audio=AsyncMock())
    async with TestClient(TestServer(webapp.make_app(api, TOKEN, "test_bot", set()))) as client:
        resp = await client.post(
            "/api/fetch", json={"vid": "abc", "mode": "chat"}, headers={"X-Init-Data": init_data()}
        )
        assert resp.status == 200
        assert api.send_audio.await_args.args == (42, "known")


async def test_concurrent_warm_and_play_share_extraction(monkeypatch):
    started, release = threading.Event(), threading.Event()
    calls = []

    def extract(url):
        calls.append(url)
        started.set()
        assert release.wait(4)
        return {"url": "audio"}

    monkeypatch.setattr(youtube, "_extract_info", extract)
    first = asyncio.create_task(asyncio.to_thread(youtube._yt_info, "song"))
    assert await asyncio.to_thread(started.wait, 2)
    waiting = threading.Event()
    original = youtube.Future.result

    def result(self, *args, **kwargs):
        waiting.set()
        return original(self, *args, **kwargs)

    # Only signal when another caller joins this specific extraction.
    job = youtube._extracting["song"]
    monkeypatch.setattr(job, "result", lambda: result(job))
    second = asyncio.create_task(asyncio.to_thread(youtube._yt_info, "song"))
    try:
        assert await asyncio.to_thread(waiting.wait, 2)
    finally:
        release.set()
    assert (await first) == (await second)
    assert calls == ["song"]
