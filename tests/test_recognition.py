"""Проверки распознавания без сети. При наличии ffmpeg тестируем и настоящий декодер."""

import asyncio
import shutil
import sys
import wave

import pytest

from musicbot import recognize as r


@pytest.fixture(autouse=True)
def isolated_hits(monkeypatch):
    monkeypatch.setattr(r, "_hits", {})


@pytest.mark.parametrize(
    ("length", "starts"),
    [
        (7, [0]),
        (10, [0, 3]),
        (17.55, [0, 7.55]),
        (20, [0, 5]),
        (35, [10, 0, 20]),
        (180, [82.5, 0, 165]),
        (float("nan"), [0, 15]),
    ],
)
def test_distinct_windows(length, starts):
    assert r._starts(length) == pytest.approx(starts)


async def test_retry_after_timeout_and_miss_then_reuse_positive_match(monkeypatch, tmp_path):
    async def duration(src):
        return 40

    async def sample(src, start):
        return bytes([int(start) + 1, 0]) * 100

    calls = []
    song = r.Recognized("Song", "Artist")

    async def ask(path, alternate):
        with wave.open(str(path)) as wav:
            calls.append(wav.readframes(1)[0])
        if len(calls) == 1:
            raise TimeoutError
        return song if len(calls) == 3 else None

    monkeypatch.setattr(r, "_duration", duration)
    monkeypatch.setattr(r, "_sample", sample)
    monkeypatch.setattr(r, "_ask_shazam", ask)
    assert await r.recognize(tmp_path / "input") == song
    assert calls == [13, 1, 26]
    assert await r.recognize(tmp_path / "input") == song
    assert calls == [13, 1, 26, 13, 1]  # промахи не кэшируются
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg not installed")
async def test_actual_short_clip_with_silent_intro(monkeypatch, tmp_path):
    src = tmp_path / "input"
    with wave.open(str(src), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(15 * 8000 * 2) + b"\x00\x40\x00\xc0" * (5 * 4000))

    calls = []

    async def ask(path, alternate):
        with wave.open(str(path)) as wav:
            assert wav.getframerate() == 44100
            assert wav.getnchannels() == 1
            calls.append(wav.getnframes())
        return r.Recognized("Song", "Artist")

    monkeypatch.setattr(r, "_ask_shazam", ask)
    assert await r.recognize(src) == r.Recognized("Song", "Artist")
    assert calls == [15 * 44100]
    assert list(tmp_path.iterdir()) == [src]


async def test_total_deadline_cleans_temp_files(monkeypatch, tmp_path):
    async def duration(src):
        return 100

    async def sample(src, start):
        return b"\x10\x00" * 100

    async def ask(path, alternate):
        await asyncio.sleep(10)

    monkeypatch.setattr(r, "_duration", duration)
    monkeypatch.setattr(r, "_sample", sample)
    monkeypatch.setattr(r, "_ask_shazam", ask)
    monkeypatch.setattr(r, "TOTAL_TIMEOUT", 0.05)
    assert await r.recognize(tmp_path / "input") is None
    assert not list(tmp_path.iterdir())


async def test_timed_out_worker_is_reaped(monkeypatch):
    spawn = asyncio.create_subprocess_exec
    children = []

    async def capture(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    with pytest.raises(TimeoutError):
        await r._run(sys.executable, "-c", "import time; time.sleep(10)", timeout=0.05)
    assert children[0].returncode is not None


async def test_short_clip_retries_only_on_true_miss(monkeypatch, tmp_path):
    async def duration(src):
        return 17.55

    calls = []

    async def sample(src, start):
        calls.append(start)
        return b"\x10\x00" * 100

    responses = iter([b'{"error":"ClientConnectorDNSError"}', b'{"title":null}', b'{"title":"Song","artist":"Artist"}'])

    async def worker(*cmd, timeout):
        return next(responses)

    monkeypatch.setattr(r, "_duration", duration)
    monkeypatch.setattr(r, "_sample", sample)
    monkeypatch.setattr(r, "_run", worker)
    assert await r.recognize(tmp_path / "input") is None
    assert calls == [0]
    assert await r.recognize(tmp_path / "input") == r.Recognized("Song", "Artist")
    assert calls == pytest.approx([0, 0, 7.55])


@pytest.mark.parametrize("target", [49000, 40091, None])
async def test_speed_correction_after_regular_misses(monkeypatch, tmp_path, target):
    async def duration(src):
        return 15

    async def sample(src, start):
        return b"\x01\x00" * 100

    rates = []

    async def ask(path, primary):
        with wave.open(str(path)) as wav:
            rate = wav.getframerate()
        rates.append(rate)
        if rate == target:
            return r.Recognized("Song", "Artist")

    monkeypatch.setattr(r, "_duration", duration)
    monkeypatch.setattr(r, "_sample", sample)
    monkeypatch.setattr(r, "_ask_shazam", ask)
    song = await r.recognize(tmp_path / "input")
    assert rates[:2] == [44100, 44100]
    assert set(rates[2:]) == {49000, 40091}
    assert not r._pending
    if target:
        assert song == r.Recognized("Song", "Artist")
        assert await r.recognize(tmp_path / "input") == song
        assert len(rates) == 4
    else:
        assert song is None


async def test_duplicate_waiter_survives_cancellation(monkeypatch):
    calls = []
    release = asyncio.Event()
    entered = asyncio.Event()

    async def ask(path, primary):
        calls.append(path)
        entered.set()
        await release.wait()
        assert path.exists()
        return r.Recognized("Song", "Artist")

    monkeypatch.setattr(r, "_ask_shazam", ask)
    first = asyncio.create_task(r._match(b"\x01\x00", 44100))
    await entered.wait()
    second = asyncio.create_task(r._match(b"\x01\x00", 44100))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await second == r.Recognized("Song", "Artist")
    assert len(calls) == 1
    assert not calls[0].exists()
    assert not r._pending


async def test_failed_correction_does_not_cancel_other_match(monkeypatch):
    async def ask(path, primary):
        with wave.open(str(path)) as wav:
            if wav.getframerate() == 49000:
                raise r._Unavailable("TimeoutError")
        await asyncio.sleep(0.01)
        return r.Recognized("Song", "Artist")

    monkeypatch.setattr(r, "_ask_shazam", ask)
    assert await r._correct_speed(b"\x01\x00") == r.Recognized("Song", "Artist")
    assert not r._pending
