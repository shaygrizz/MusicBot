"""Распознавание голоса, аудио и видео через ShazamIO."""

import asyncio
import hashlib
import json
import logging
import math
import os
import sys
import tempfile
import wave
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

SAMPLE_SECONDS = 15
TOTAL_TIMEOUT = 24
WORKER_TIMEOUT = 8
_requests = asyncio.Semaphore(2)  # ограничивает число записей в памяти
_slots = asyncio.Semaphore(2)  # одновременно до двух ffmpeg или процессов ShazamIO на весь бот

HERE = Path(__file__).parent
_LOCAL_PY = HERE.parent / ".venv312" / "Scripts" / "python.exe"
WORKER_PY = Path(os.getenv("SHAZAM_PYTHON") or (_LOCAL_PY if _LOCAL_PY.exists() else sys.executable))
WORKER = HERE / "shazam_worker.py"


@dataclass
class Recognized:
    title: str
    artist: str
    cover: str = ""
    url: str = ""


# Только успешные ответы, без самих записей. Сбой сети не мешает повторной попытке.
_hits: dict[bytes, Recognized] = {}


async def _run(*cmd: str, timeout: float) -> bytes:
    async with _slots:
        return await _execute(*cmd, timeout=timeout)


async def _execute(*cmd: str, timeout: float) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        async with asyncio.timeout(timeout):
            out, err = await proc.communicate()
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(err.decode(errors="ignore")[-300:])
    return out


async def _duration(src: Path) -> float:
    try:
        out = await _run(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=nw=1:nk=1",
            str(src),
            timeout=3,
        )
        return float(out)
    except (OSError, ValueError, TimeoutError, RuntimeError):
        return 0.0  # даже без длительности ffmpeg часто может извлечь звук


def _starts(length: float) -> list[float]:
    """Середина часто чище вступления. В коротких роликах не повторяем почти одинаковые окна."""
    if not math.isfinite(length) or length <= 0:
        return [0.0, SAMPLE_SECONDS]
    last = max(0.0, length - SAMPLE_SECONDS)
    if length < 10:
        return [0.0]
    if last < 3:
        # После промаха в ролике с речью в начале пробуем только последние 7–10 с.
        return [0.0, length - min(10, length * 0.7)]
    if last < 10:
        return [0.0, last]
    return [last / 2, 0.0, last]


async def _sample(src: Path, start: float) -> bytes:
    """До 15 с PCM, моно 44.1 кГц, без декодирования видеодорожки."""
    return await _run(
        "ffmpeg",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-ss",
        f"{start:.2f}",
        "-i",
        str(src),
        "-t",
        str(SAMPLE_SECONDS),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "44100",
        "-f",
        "s16le",
        "pipe:1",
        timeout=5,
    )


class _Unavailable(Exception):
    """Проблема сервиса или окружения. Другой фрагмент её не исправит."""


async def _ask_shazam(sample: Path, alternate: bool) -> Recognized | None:
    try:
        args = ["--alternate"] if alternate else []
        out = await _run(str(WORKER_PY), str(WORKER), str(sample), *args, timeout=15 if alternate else WORKER_TIMEOUT)
    except (OSError, RuntimeError) as exc:
        raise _Unavailable(str(exc)[-150:] or type(exc).__name__) from exc
    lines = out.decode(errors="ignore").strip().splitlines()
    data = json.loads(lines[-1]) if lines else {}
    if data.get("error"):
        raise _Unavailable(data["error"])
    title = (data.get("title") or "").strip()
    if not title:
        return None
    return Recognized(
        title=title, artist=data.get("artist") or "", cover=data.get("cover") or "", url=data.get("url") or ""
    )


@dataclass
class _Pending:
    task: asyncio.Task[Recognized | None]
    waiters: int = 0


_pending: dict[tuple[bytes, int, bool], _Pending] = {}


async def _identify(pcm: bytes, rate: int, primary: bool) -> Recognized | None:
    # Независимая папка: первый клиент может отменить запрос и удалить свой файл.
    with tempfile.TemporaryDirectory() as tmp:
        sample = Path(tmp) / "sample.wav"
        with wave.open(str(sample), "wb") as wav:
            wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            wav.writeframes(pcm)
        return await _ask_shazam(sample, primary)


async def _match(pcm: bytes, rate: int, primary: bool = False) -> Recognized | None:
    key = hashlib.blake2b(pcm, digest_size=16).digest()
    if key in _hits:
        return _hits[key]
    job = (key, rate, primary)
    item = _pending.get(job)
    if item is None:
        item = _pending[job] = _Pending(asyncio.create_task(_identify(pcm, rate, primary)))
    item.waiters += 1
    try:
        found = await asyncio.shield(item.task)
        if found and key not in _hits:
            if len(_hits) >= 128:
                _hits.pop(next(iter(_hits)))
            _hits[key] = found
        return found
    finally:
        item.waiters -= 1
        if not item.waiters:
            _pending.pop(job)
            if not item.task.done():
                item.task.cancel()
                await asyncio.gather(item.task, return_exceptions=True)


async def _correct_speed(pcm: bytes) -> Recognized | None:
    # Ускорение или замедление на 10% вместе с высотой тона. Меняем только заголовок WAV.
    tasks = [asyncio.create_task(_match(pcm, round(44100 / speed))) for speed in (0.9, 1.1)]
    try:
        for response in asyncio.as_completed(tasks):
            try:
                if found := await response:
                    return found
            except (_Unavailable, OSError, RuntimeError, ValueError, wave.Error) as e:
                # Другая поправка уже выполняется и всё ещё может дать совпадение.
                logging.warning("поправка скорости не удалась: %s", str(e)[:150] or type(e).__name__)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return None


async def recognize(src: Path) -> Recognized | None:
    """До трёх окон. У коротких записей после промаха пробуем поправку скорости в рамках общего срока."""
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT), _requests:
            length = await _duration(src)
            retry = None
            for i, start in enumerate(_starts(length)):
                try:
                    pcm = await _sample(src, start)
                    if not pcm.strip(b"\0"):
                        continue
                    if found := await _match(pcm, 44100, i == 0):
                        return found
                    if retry is None and 5 <= length < 25:
                        retry = pcm
                except (OSError, RuntimeError, ValueError, wave.Error) as e:
                    logging.warning("распознавание с %.1f с не удалось: %s", start, str(e)[:150] or type(e).__name__)
            if retry:
                return await _correct_speed(retry)
    except _Unavailable as e:
        logging.warning("Shazam недоступен: %s", e)
    except TimeoutError:
        logging.warning("истёк общий срок распознавания (%s с)", TOTAL_TIMEOUT)
    return None
