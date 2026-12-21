import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from musicbot import bot, db, texts
from musicbot.providers import clips
from musicbot.search import fetch
from musicbot.web.app import _track_source

CLIP = clips.CATALOG[0]
YT = f"https://www.youtube.com/watch?v={CLIP.youtube_id}"


@pytest.fixture
async def ready(tmp_path, monkeypatch, result):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "buttons.db"))
    monkeypatch.setattr(bot, "allowed", lambda uid: True)
    monkeypatch.setattr(bot, "start_prefetch", Mock())
    await db.init_db()
    return result(CLIP.title, CLIP.artist, 244, url=YT)


async def test_album_and_clip_are_separate_and_old_buttons_can_recover(ready, monkeypatch):
    kb = await bot.results_keyboard([ready, ready])
    assert len(kb.inline_keyboard) == 3
    album, clip = [row[0].callback_data for row in kb.inline_keyboard[:2]]
    assert "4:27" in kb.inline_keyboard[1][0].text
    assert (await bot.load_track(album.split(":")[-1]))[0] == YT
    assert await bot.load_track(clip.split(":")[-1]) == (CLIP.page, CLIP.track())
    assert _track_source(CLIP.artist, CLIP.track().title, 267, CLIP.page) == CLIP.page
    cb = SimpleNamespace(
        data=album,
        from_user=SimpleNamespace(id=1),
        answer=AsyncMock(),
        message=SimpleNamespace(chat=SimpleNamespace(id=1), answer=AsyncMock()),
    )
    api = AsyncMock()
    monkeypatch.setattr(bot.search, "fetch_audio", AsyncMock(side_effect=RuntimeError("not a bot")))
    await bot.on_download(cb, api)
    assert cb.message.answer.await_args.args[0] == texts.say("clip_available")
    retry = cb.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert await bot.load_track(retry.callback_data.split(":")[-1]) == (CLIP.page, CLIP.track())
    api.send_audio.assert_not_called()
    await db.set_cached("audio:" + CLIP.page, "cached-video", CLIP.track().title, CLIP.artist, 267)
    cb.data = retry.callback_data
    await bot.on_download(cb, api)
    assert api.send_audio.await_args.args == (1, "cached-video")
    assert await db.get_cached("audio:" + YT) is None


async def test_clip_start_link_and_recent_prefetch(ready, monkeypatch):
    schedule = AsyncMock()
    monkeypatch.setattr(bot, "_schedule_prefetch", schedule)
    await bot.warm_recent_clip()
    schedule.assert_not_awaited()
    await bot.results_keyboard([ready])
    await bot.warm_recent_clip()
    schedule.assert_awaited_once_with([CLIP.track()])
    msg = AsyncMock()
    msg.from_user = SimpleNamespace(id=1, full_name="Test")
    await bot.start(msg, SimpleNamespace(args="clip_" + CLIP.youtube_id))
    button = msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert (await bot.load_track(button.callback_data.split(":")[-1]))[0] == CLIP.page


async def test_expired_interest_and_other_songs(ready, monkeypatch, result):
    await bot.results_keyboard([ready])
    monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: time.time() + 90000))
    assert not await db.recently_offered(YT)
    assert clips.alternative(result(CLIP.title, "Zarah Leander")) is None
    assert clips.alternative(result(CLIP.title + " (Live)", CLIP.artist)) is None
    assert clips.for_query("Silly — Ich sag nicht ja") == CLIP


async def test_clip_does_not_fall_back_to_another_version(monkeypatch):
    call = AsyncMock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(fetch, "download", call)
    with pytest.raises(RuntimeError, match="unavailable"):
        await fetch._fetch_audio(CLIP.page, CLIP.track())
    call.assert_awaited_once_with(CLIP.page, "audio", CLIP.track(), fallbacks=False)


@pytest.mark.parametrize("change", ["foreign", "short", "partial", "protected", "valid"])
def test_accept_only_complete_same_origin_plain_audio(monkeypatch, change):
    master = b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,URI="sound.m3u8"'
    raw = b"#EXTM3U\n#EXTINF:267,\npart.ts\n#EXT-X-ENDLIST"
    if change == "foreign":
        raw = raw.replace(b"part.ts", b"https://example.org/part.ts")
    if change == "short":
        raw = raw.replace(b"267", b"30")
    if change == "partial":
        raw = raw.replace(b"#EXT-X-ENDLIST", b"")
    if change == "protected":
        raw = raw.replace(b"#EXTINF", b"#EXT-X-KEY:METHOD=AES-128\n#EXTINF")
    reader = Mock(side_effect=[(clips._HOST + "/index.m3u8", master), (clips._HOST + "/sound.m3u8", raw)])
    monkeypatch.setattr(clips, "_read", reader)
    if change == "valid":
        assert clips._parts(CLIP, 100) == [clips._HOST + "/part.ts"]
    else:
        with pytest.raises(RuntimeError):
            clips._parts(CLIP, 100)
