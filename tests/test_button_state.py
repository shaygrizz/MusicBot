from types import SimpleNamespace

import pytest

from musicbot import bot, db, playlist_bot


@pytest.fixture
async def button_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "buttons.db"))
    await db.init_db()


async def test_results_survive_restart_and_busy_bot(button_db, result):
    track = result("Song", "Artist", 200)
    track.loose = True
    deep = await db.save_button("deep", "song")
    extra = await bot.link_buttons("https://example.org/video")
    versions = await bot.remember_all("Artist", "Song", deep, extra)
    kb = await bot.results_keyboard([track], deep, all_key=versions)
    data = [row[0].callback_data for row in kb.inline_keyboard]
    assert all(len(d.encode()) <= 64 for d in data)
    await db.save_buttons("track", [["other", None]] * 10001)
    await db.init_db()
    key = data[0].split(":")[2]
    assert await bot.load_track(key) == (track.url, track)
    assert await db.get_button("deep", key) is None
    artist, title, deep_key, rows = await db.get_button("allv", data[1].split(":")[1])
    assert (artist, title, deep_key) == ("Artist", "Song", deep)
    assert await db.get_button("deep", data[2].split(":")[1]) == "song"
    assert await bot.load_track(rows[0][0]["callback_data"].split(":")[2]) == ("https://example.org/video", None)


async def test_playlist_expiry_and_cancel(button_db, monkeypatch):
    now = 1000
    monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: now))
    key = await db.save_button("pl", {"tracks": []})
    whole = await playlist_bot.whole_playlist_button(
        "https://www.youtube.com/watch?v=4NRXx6U8ABQ&list=PL4fGSI1pDJn6puJdseH2Rt9sMvt9E2M4i"
    )
    link = whole.callback_data.split(":")[1]
    now += 6 * 86400
    assert await db.get_button("pl", key) == {"tracks": []}
    assert await db.get_button("plr", link)
    await db.delete_button("pl", key)
    assert await db.get_button("pl", key) is None
    now += 86400
    assert await db.get_button("plr", link) is None
