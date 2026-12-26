import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from musicbot import audio_tags, bot, db, download, recognize, shazam_worker
from musicbot.search import engine
from musicbot.search.fetch import reject_reason
from musicbot.search.models import Canon, Outcome
from musicbot.search.ranking import merge
from musicbot.search.text import catalog_language


@pytest.fixture
async def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "buttons.db"))
    monkeypatch.setattr(bot.paths, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(bot, "allowed", lambda uid: True)
    monkeypatch.setattr(bot, "start_prefetch", Mock())
    await db.init_db()


async def test_named_track_skips_stalled_artist_and_other_sources(monkeypatch, result):
    async def lookup(fn, *args):
        if fn is engine.itunes:
            return [Canon("Baiuca", "Veleno", 190)]
        if fn is engine.search_ytm_top:
            return [result("Veleno", "Baiuca", 190)]
        await asyncio.Event().wait()

    monkeypatch.setattr(engine, "safe_call", lookup)
    monkeypatch.setattr(engine, "EARLY_EXIT", True)
    out = await asyncio.wait_for(engine._search_impl("Baiuca Veleno", 8, False), timeout=0.5)
    assert out.results[0].exact and out.partial


async def test_alternate_fingerprint_only_after_no_match():
    match = {"track": {"title": "Song"}}
    api = SimpleNamespace(
        recognize=AsyncMock(side_effect=[{}, match, {"error": 503}, {}]), recognize_song=AsyncMock(return_value=match)
    )
    assert await shazam_worker.identify(api, "a", None, True) == match
    assert await shazam_worker.identify(api, "b", None, True) == match
    assert await shazam_worker.identify(api, "c", None, True) == {"error": 503}
    assert await shazam_worker.identify(api, "d", None, False) == {}
    api.recognize_song.assert_awaited_once_with("a")


def test_metadata_fallback(monkeypatch, tmp_path):
    media = SimpleNamespace(file_name="Artist_—_Title.flac")
    assert audio_tags.hint(media, None) == ("Artist", "Title")
    monkeypatch.setattr(audio_tags.mutagen, "File", lambda *a, **k: {"artist": ["A"], "title": ["B"]})
    assert audio_tags.hint(media, tmp_path / "input") == ("A", "B")
    assert audio_tags.hint(SimpleNamespace(file_name="123.ogg", title="voice_123"), None) is None


async def test_recognized_track_delivers_audio_and_reuses_file_id(isolated, monkeypatch, tmp_path):
    status = AsyncMock()
    rec = recognize.Recognized("Veleno", "Baiuca")
    await bot.show_match(status, rec)
    kb = status.edit_text.await_args.kwargs["reply_markup"]
    keys = [row[0].callback_data for row in kb.inline_keyboard]
    assert [k.split(":")[0] for k in keys] == ["dl", "allv", "deep"]
    cb = SimpleNamespace(
        data=keys[0],
        from_user=SimpleNamespace(id=12),
        message=SimpleNamespace(chat=SimpleNamespace(id=31)),
        answer=AsyncMock(),
    )
    tg = AsyncMock()
    tg.send_audio.return_value = SimpleNamespace(audio=SimpleNamespace(file_id="stored"))
    folder = tmp_path / "audio"
    folder.mkdir()
    path = folder / "test.mp3"
    path.write_bytes(b"fixture")
    loader = AsyncMock(return_value=download.Downloaded(path, None, rec.title, rec.artist, 190, "test", folder))
    monkeypatch.setattr(bot.search, "fetch_audio", loader)
    await bot.on_download(cb, tg)
    await bot.on_download(cb, tg)
    assert loader.await_count == 1
    assert tg.send_audio.await_count == 2
    assert tg.send_audio.await_args_list[0].args[1].path == path
    assert tg.send_audio.await_args.args == (31, "stored")
    assert not folder.exists()


@pytest.mark.parametrize("size", [123, 25 * 1024 * 1024])
async def test_tag_guess_on_miss_or_oversize(isolated, size, monkeypatch, result):
    status = AsyncMock()
    m = SimpleNamespace(
        audio=SimpleNamespace(title="Veleno", performer="Baiuca", file_size=size),
        voice=None,
        from_user=SimpleNamespace(id=12, full_name="Test"),
        answer=AsyncMock(return_value=status),
    )
    tg = AsyncMock()
    monkeypatch.setattr(bot.recognize, "recognize", AsyncMock(return_value=None))
    track = result("Veleno", "Baiuca", 191)
    track.verified = True
    lookup = AsyncMock(return_value=Outcome([track]))
    monkeypatch.setattr(bot.search, "search", lookup)
    versions = AsyncMock()
    monkeypatch.setattr(bot.search, "versions", versions)
    await bot.on_media(m, tg)
    assert tg.download.await_count == int(size == 123)
    lookup.assert_awaited_once_with("Baiuca Veleno")
    versions.assert_not_awaited()
    assert status.edit_text.await_args.args[0] == bot.texts.say("tag_guess", query="Baiuca Veleno")


def test_named_remix_over_original(result):
    remix = result("Kora (Cornelius Remix)", "GoGo Penguin", 204)
    original = result("Kora", "GoGo Penguin", 204)
    hits = merge([original, remix], [Canon("GoGo Penguin", "Kora", 204)], "GoGo Penguin Kora Cornelius Remix", 8)
    assert hits[0].url == remix.url
    assert reject_reason(remix, original)


@pytest.mark.parametrize(("q", "lang"), [("夢中人", "zh_TW"), ("春と修羅", "ja"), ("새소년", "ko"), ("Кино", "en")])
def test_localized_catalog(q, lang):
    assert catalog_language(q) == lang


async def test_block_changes_search_cache_and_waits_for_matching_alternate(monkeypatch, result):
    song = Canon("Silly", "Ich sag nicht ja", 244)
    blocked = False

    async def lookup(fn, *args):
        if fn is engine.deezer:
            return [song]
        if fn is engine.search_ytm_top:
            return [result(song.title, song.artist, 244, source="top", url="https://youtu.be/example")]
        if fn is engine.search_soundcloud:
            await asyncio.sleep(0.02)
            return [result(song.title, song.artist, 244, source="sc", url="https://soundcloud.com/example/track")]
        if fn is engine.deezer_artist:
            await asyncio.sleep(0.01)
        return []

    monkeypatch.setattr(engine, "safe_call", lookup)
    monkeypatch.setattr(engine, "youtube_block_left", lambda: 60 if blocked else 0)
    monkeypatch.setattr(engine, "_search_cache", {})
    monkeypatch.setattr(engine, "_from_db", AsyncMock(return_value=None))
    monkeypatch.setattr(engine, "_to_db", AsyncMock())
    q = "Silly Ich sag nicht ja"
    assert (await engine.search(q)).results[0].source == "top"
    blocked = True
    out = await engine.search(q)
    assert out.results[0].source == "sc" and out.results[0].exact
    assert out.partial


@pytest.mark.parametrize("stalled", ["artist", "catalog", "other"])
async def test_exact_available_track_does_not_wait_for_unrelated_sources(stalled, monkeypatch, result):
    slow = {"artist": engine.deezer_artist, "catalog": engine.yandex, "other": engine.archive.search}[stalled]

    async def lookup(fn, *args):
        if fn is slow:
            await asyncio.Event().wait()
        if fn is engine.itunes:
            return [Canon("Test Artist", "Track", 180)]
        if fn is engine.search_ytm_top:
            return [result("Track", "Test Artist", 180, source="top")]
        if fn is engine.search_soundcloud:
            await asyncio.sleep(0.01)
            return [result("Track", "Test Artist", 180, source="sc", url="https://example.org/audio")]
        return []

    monkeypatch.setattr(engine, "youtube_block_left", lambda: 120)
    monkeypatch.setattr(engine, "safe_call", lookup)
    monkeypatch.setattr(engine, "EARLY_EXIT", True)
    out = await asyncio.wait_for(engine._search_impl("Test Artist Track", 8, False), timeout=0.5)
    assert out.partial and out.results[0].exact and out.results[0].source == "sc"
