import asyncio
import time
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from musicbot import bot, db, download, favorites, metrics, recordings, search
from musicbot.download import chain
from musicbot.search import engine, sources
from musicbot.search.catalogs import canon_relevant
from musicbot.search.models import Canon, Outcome
from musicbot.search.text import query_tokens


@pytest.fixture
async def cache(tmp_path, monkeypatch, result):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "bot.db"))
    await db.init_db()
    t = result("Ich sag nicht ja", "Silly", 244, url="https://www.youtube.com/watch?v=abcdefghijk")
    t.exact = t.verified = True
    t.isrc = "DE-ABC-10-12345"
    return t


async def test_exact_recording_speed_path_survives_restart(cache, monkeypatch):
    await db.fav_add(1, cache.artist, cache.title, via="bot")
    await recordings.save(cache.url, "known", cache, cache)
    await db.init_db()
    assert await db.fav_has(1, cache.artist, cache.title)
    other = replace(cache, url="https://soundcloud.com/test/track", duration=245)
    assert (await recordings.lookup(other))[0] == "known"
    assert (await recordings.quick("SILLY   Ich sag nicht ja")).results[0].url == cache.url
    monkeypatch.setattr(bot.search, "search", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(bot, "start_prefetch", Mock())
    message = AsyncMock()
    await bot.run_search(message, "Silly Ich sag nicht ja")
    bot.search.search.assert_not_awaited()
    kb = message.answer.return_value.edit_text.await_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data.startswith("dl:a:")
    await db.invalidate_file("known")
    assert await recordings.lookup(other) is None
    assert await recordings.quick("Silly Ich sag nicht ja") is None


async def test_no_alias_for_ambiguous_mixes_or_overwritten_file(cache):
    await recordings.save(cache.url, "known", cache, cache)
    for changes in (
        dict(title="Ich sag nicht ja (Acoustic)"),
        dict(artist="Other"),
        dict(duration=250),
        dict(duration=0),
        dict(loose=True),
        dict(isrc="DEABC1099999"),
    ):
        assert not await recordings.lookup(replace(cache, **changes))
    alternate = replace(cache, duration=265, url="second")
    await recordings.save("second", "other", alternate, alternate)
    assert not await recordings.quick("Silly Ich sag nicht ja")
    await db.set_cached("audio:" + cache.url, "changed", "Other", "Other", 244)
    assert not await recordings.lookup(cache)


async def test_personal_favorites_do_not_share_file_ids(cache):
    key = search.lazy_for(cache.artist, cache.title, cache.duration)
    await db.set_cached(f"private:1:{key}", "secret", cache.title, cache.artist, cache.duration)
    item = dict(artist=cache.artist, title=cache.title, duration=cache.duration)
    assert (await favorites._cached(item, 1))[0] == "secret"
    assert await favorites._cached(item, 2) is None
    assert not await recordings.lookup(cache)
    assert not await recordings.quick(f"{cache.artist} {cache.title}")


async def test_concurrent_users_upload_once_then_get_telegram_copy(cache, tmp_path, monkeypatch):
    folder = tmp_path / "wd"
    folder.mkdir()
    d = download.Downloaded(folder / "file.mp3", None, cache.title, cache.artist, 244, "test", folder)
    d.path.write_bytes(b"fixture")

    async def load(*_):
        await asyncio.sleep(0.03)
        return d

    fetch = AsyncMock(side_effect=load)
    monkeypatch.setattr(bot.search, "fetch_audio", fetch)
    monkeypatch.setattr(bot, "allowed", lambda _: True)
    key = await db.save_button("track", [cache.url, asdict(cache)])
    api = AsyncMock()
    api.send_audio.return_value = SimpleNamespace(audio=SimpleNamespace(file_id="stored"))

    def callback(uid):
        return SimpleNamespace(
            from_user=SimpleNamespace(id=uid),
            data="dl:a:" + key,
            answer=AsyncMock(),
            message=SimpleNamespace(chat=SimpleNamespace(id=uid), answer=AsyncMock()),
        )

    await asyncio.gather(*(bot.on_download(callback(i), api) for i in range(1, 6)))
    fetch.assert_awaited_once()
    assert api.send_audio.await_count == 5
    assert sum(c.args[1] == "stored" for c in api.send_audio.await_args_list) == 4
    assert not bot._uploads and not folder.exists()


async def test_unavailable_source_pauses_then_recovers(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(metrics, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    source = Mock(side_effect=[RuntimeError("HTTP 451"), RuntimeError("HTTP 451"), ["ok"]])
    source.__name__ = "example_for_test"
    for _ in range(3):
        assert await sources.safe_call(source) == []
    assert source.call_count == 2
    assert metrics.cooldown("Source · example_for_test") == 60
    clock[0] += 61
    assert await sources.safe_call(source) == ["ok"]


async def test_analytics_do_not_expose_failures_or_raw_queries_by_default(cache, monkeypatch):
    monkeypatch.setattr(metrics, "SHOW_MISSES", False)
    metrics.record("Search", time.monotonic(), "Empty", "private search term")
    data = (await db.admin_overview())["quality"]
    assert data["series"]["Search"]["errors"]["Empty"] >= 1
    assert "private search term" not in str(data)
    assert data["indexed"] == 0


async def test_empty_search_tries_deep_and_keeps_audio_button(cache, monkeypatch):
    lookup = AsyncMock(side_effect=[Outcome(), Outcome([cache])])
    monkeypatch.setattr(bot.search, "search", lookup)
    monkeypatch.setattr(bot, "start_prefetch", Mock())
    m = AsyncMock()
    await bot.run_search(m, cache.title)
    lookup.assert_awaited_with(cache.title, deep=True)
    assert (
        m.answer.return_value.edit_text.await_args.kwargs["reply_markup"]
        .inline_keyboard[0][0]
        .callback_data.startswith("dl:a:")
    )


async def test_public_archive_route_only_in_deep_search(result, monkeypatch):
    ia = result("Fur Elise", "Zell Denver", 77, source="ia", url="ia://FurElise_353")

    async def fake(fn, *args):
        return [ia] if fn is engine.archive.search else []

    monkeypatch.setattr(engine, "safe_call", fake)
    assert not (await engine._search_impl("Zell Denver Fur Elise", 8, False)).results
    assert (await engine._search_impl("Zell Denver Fur Elise", 8, True)).results[0].url == ia.url
    name, _, yt = next(chain._strategies(ia.url, "audio", ia))
    assert name == "archive" and not yt


def test_artist_typo_needs_matching_title():
    assert canon_relevant(Canon("Silly", "Ich sag nicht ja", 244), query_tokens("Sily Ich sag nicht ja"))
    assert not canon_relevant(Canon("Silly", "Alles rot", 244), query_tokens("Sily Ich sag nicht ja"))
