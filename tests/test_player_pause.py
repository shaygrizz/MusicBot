import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from musicbot import bot, db, favorites
from musicbot.download import chain, fallbacks, youtube
from musicbot.search import engine, warm

YT = "https://www.youtube.com/watch?v=d5t9KOaHKPw"


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    for name, value in dict(
        _failures=0, _blocked_until=0.0, _reason="", _accepted=0, _pauses=0, _probing=False, _info_cache={}
    ).items():
        monkeypatch.setattr(youtube, name, value)
    clock = [1000.0]
    monkeypatch.setattr(youtube, "time", SimpleNamespace(time=lambda: clock[0]))
    return clock


def test_repeated_refusals_do_not_extend_same_incident(reset):
    for seconds in (120, 240, 480, 960, 1800, 1800):
        with pytest.raises(RuntimeError, match="not a bot"), youtube.player_request():
            raise RuntimeError("Sign in to confirm you’re not a bot")
        reset[0] += 1
        youtube.note_refusal("not a bot")
        assert youtube.youtube_block_left() == seconds - 1
        reset[0] += seconds
    assert youtube.youtube_status()["pauses"] == 6
    with youtube.player_request():
        assert youtube.youtube_status()["probing"]
    assert not youtube.youtube_status()["pending"]
    youtube.block_youtube()
    assert youtube.youtube_block_left() == 120


@pytest.mark.parametrize(
    "message", ["HTTP Error 429: Too Many Requests", "HTTP 429", "Sign in to confirm you're NOT A BOT"]
)
def test_challenge_and_rate_limit(monkeypatch, reset, message):
    entered = []

    def refuse(*a):
        entered.append(1)
        raise RuntimeError(message)

    monkeypatch.setattr(youtube, "yt_dlp", SimpleNamespace(YoutubeDL=refuse))
    with pytest.raises(RuntimeError):
        youtube._yt_info(YT)
    assert youtube.youtube_block_left() == 120
    for _ in range(50):
        with pytest.raises(RuntimeError, match="временно пропущен"):
            youtube._yt_info(YT)
    assert len(entered) == 1


def test_only_one_recovery_request_at_a_time(reset, monkeypatch):
    monkeypatch.setattr(youtube, "_extract_slots", threading.BoundedSemaphore(3))
    youtube.block_youtube()
    reset[0] += 121
    with youtube.player_request(), ThreadPoolExecutor(4) as pool:

        def other():
            with pytest.raises(RuntimeError, match="временно пропущен"), youtube.player_request():
                pytest.fail("duplicate recovery request")

        list(pool.map(lambda _: other(), range(10)))
    assert youtube.youtube_status()["received"] == 1


async def test_search_does_not_download_six_youtube_files(monkeypatch, result):
    monkeypatch.setattr(bot.search, "fetch_audio", AsyncMock())
    monkeypatch.setattr(db, "cached_audio_urls", AsyncMock(return_value=set()))
    await bot._schedule_prefetch([result("song", url=YT + str(i)) for i in range(8)])
    await bot._schedule_prefetch([result("song", url="lazy://artist")])
    assert not bot._prefetching
    bot.search.fetch_audio.assert_not_called()


def test_no_idle_ping(monkeypatch):
    monkeypatch.setattr(warm, "WARM_INTERVAL", 0)
    monkeypatch.setattr(warm, "get_ytm", Mock(side_effect=AssertionError))
    warm._ping(False)
    monkeypatch.setattr(warm, "WARM_INTERVAL", 45)
    youtube.block_youtube()
    warm._ping(False)


async def test_no_player_search_or_expanded_video_queries_during_pause(monkeypatch):
    called = []

    async def lookup(fn, *args):
        called.append(fn)
        return []

    youtube.block_youtube()
    monkeypatch.setattr(engine, "safe_call", lookup)
    await engine._search_impl("Silly Ich sag nicht ja", 10, True)
    assert engine.search_youtube not in called
    assert called.count(engine.search_ytm) == 1
    assert engine.archive.search in called and engine.search_audius in called


def test_pasted_url_uses_public_metadata_not_player_during_pause(monkeypatch):
    youtube.block_youtube()
    player = Mock()
    monkeypatch.setattr(fallbacks, "get_ytm", player)
    monkeypatch.setattr(
        fallbacks.net, "get_json", lambda *a, **k: dict(title="Silly - Ich sag nicht ja", author_name="SillyVEVO")
    )
    song = fallbacks._youtube_song(YT)
    assert (song.artist, song.title) == ("Silly", "Ich sag nicht ja")
    player.assert_not_called()


async def test_long_pause_does_not_stall_playlist(monkeypatch):
    youtube.block_youtube(600)
    monkeypatch.setattr(favorites, "_cached", AsyncMock(return_value=None))
    monkeypatch.setattr(favorites.search, "fetch_audio", AsyncMock(side_effect=RuntimeError("offline")))
    monkeypatch.setattr(favorites.asyncio, "sleep", AsyncMock())
    with pytest.raises(RuntimeError, match="offline"):
        await favorites.prepare_track(1, dict(artist="Silly", title="Ich sag nicht ja", duration=244, url=YT))
    favorites.asyncio.sleep.assert_not_awaited()


def test_no_retry_during_a_single_download(monkeypatch, tmp_path):
    monkeypatch.setattr(chain, "DOWNLOAD_DIR", tmp_path)
    fast = Mock(side_effect=RuntimeError("HTTP Error 429"))
    monkeypatch.setattr(chain, "fast_audio", fast)
    monkeypatch.setattr(chain, "ytdlp_run", Mock(side_effect=AssertionError("unexpected retry")))
    with pytest.raises(RuntimeError, match="429"):
        chain._download_sync(YT, "audio", fallbacks=False)
    assert fast.call_count == 1 and youtube.youtube_status()["reason"] == "HTTP 429"


def test_stream_and_file_share_player_result_without_filesize(monkeypatch, tmp_path):
    info = dict(
        id="d5t9KOaHKPw", url="https://example.org/test", protocol="https", ext="m4a", formats=[{"format_id": "audio"}]
    )
    player = Mock()
    player.extract_info.return_value = info

    def process(data, download):
        assert download and data == info
        data["formats"].clear()
        (tmp_path / "test.m4a").write_bytes(b"test")
        return data

    player.process_ie_result.side_effect = process
    monkeypatch.setattr(youtube.yt_dlp, "YoutubeDL", lambda opts: nullcontext(player))
    assert youtube.stream_source("https://youtu.be/d5t9KOaHKPw?si=test")[0] == info["url"]
    with pytest.raises(RuntimeError, match="обычная загрузка"):
        youtube.fast_audio(YT, tmp_path)
    path, _ = youtube.ytdlp_run(YT, "audio", tmp_path, None)
    assert path.read_bytes() == b"test"
    player.extract_info.assert_called_once_with(YT, download=False)
    assert info["formats"] and youtube.youtube_status()["received"] == 1
    youtube.forget("https://music.youtube.com/watch?v=d5t9KOaHKPw")
    assert youtube._cached_info(YT) is None


def test_pasted_link_ignores_unrelated_queue_items(monkeypatch):
    ytm = Mock()
    ytm.get_watch_playlist.return_value = {
        "tracks": [dict(videoId="differentID", title="Wrong", artists=[dict(name="Other")], length="3:00")]
    }
    monkeypatch.setattr(fallbacks, "get_ytm", lambda: ytm)
    monkeypatch.setattr(fallbacks.net, "get_json", lambda *a, **kw: dict(title="Artist - Song (Official Video)"))
    song = fallbacks._youtube_song(YT)
    assert (song.artist, song.title) == ("Artist", "Song")
    ytm.get_song.assert_not_called()


def test_paused_link_rejects_preview_and_respects_provider_cooldown(monkeypatch, tmp_path):
    youtube.block_youtube()
    monkeypatch.setattr(chain, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(chain.metrics, "cooldown", lambda name: name == "Backup · hitmo")
    monkeypatch.setattr(chain, "leading_silence", lambda path: 0)
    monkeypatch.setattr(fallbacks.net, "get_json", lambda *a, **kw: dict(title="Artist - Song", author_name="Artist"))
    monkeypatch.setattr(fallbacks, "_hitmo_by_title", lambda *a: pytest.fail("provider on cooldown"))
    monkeypatch.setattr(fallbacks, "probe_duration", lambda path: 30 if path.stem == "preview" else 198)

    def write(wd, name):
        path = wd / name
        path.write_bytes(b"test")
        return path, {}

    monkeypatch.setattr(fallbacks, "_soundcloud", lambda query, kind, wd, meta: write(wd, "preview.mp3"))
    monkeypatch.setattr(fallbacks, "_audius_by_title", lambda meta, wd: write(wd, "track.mp3"))
    monkeypatch.setattr(fallbacks, "_dydki", lambda *a: (_ for _ in ()).throw(RuntimeError("unavailable")))
    d = chain._download_sync(YT, "audio")
    assert (d.path.name, d.duration, d.artist, d.title) == ("track.mp3", 198, "Artist", "Song")
    assert youtube.youtube_status()["received"] == 0
    d.cleanup()


def test_blocked_first_pair_starts_together_before_unavailable_hosts(monkeypatch, tmp_path, result):
    youtube.block_youtube()
    monkeypatch.setattr(chain, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(chain.metrics, "cooldown", lambda name: 0)
    monkeypatch.setattr(chain, "leading_silence", lambda _: 0)
    monkeypatch.setattr(chain, "probe_duration", lambda _: 180)
    monkeypatch.setattr(chain, "FALLBACK_DELAY", 30)
    ready = threading.Barrier(2, timeout=2)
    calls = []

    def provider(name):
        def download(wd):
            calls.append(name)
            if name in ("hitmo", "dydki"):
                raise RuntimeError("unavailable")
            ready.wait()
            path = wd / (name + ".mp3")
            path.write_bytes(b"test")
            return path, {"duration": 180}

        return name, download, False

    pairs = [provider(n) for n in ("hitmo", "soundcloud", "audius", "dydki")]
    d = chain._by_title(pairs, "audio", result("Track", "Artist", 180), None)
    assert sorted(calls) == ["audius", "soundcloud"]
    d.cleanup()
