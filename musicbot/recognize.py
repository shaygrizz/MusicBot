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


async def _try_sample(src: Path, start: float, primary: bool) -> Recognized | None:
    pcm = await _sample(src, start)
    if not pcm.strip(b"\0"):  # пустой фрагмент или цифровая тишина
        return None
    key = hashlib.blake2b(pcm, digest_size=16).digest()
    if key in _hits:
        return _hits[key]
    with tempfile.TemporaryDirectory(dir=src.parent) as tmp:
        sample = Path(tmp) / "sample.wav"
        with wave.open(str(sample), "wb") as wav:
            wav.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
            wav.writeframes(pcm)
        found = await _ask_shazam(sample, primary)
    if found:
        if len(_hits) >= 128:
            _hits.pop(next(iter(_hits)))
        _hits[key] = found
    return found


async def recognize(src: Path) -> Recognized | None:
    """До трёх попыток, останавливаемся при первом совпадении. Общий срок включает очередь."""
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT), _slots:
            for i, start in enumerate(_starts(await _duration(src))):
                try:
                    found = await _try_sample(src, start, i == 0)
                    if found:
                        return found
                except (OSError, RuntimeError, ValueError, wave.Error) as e:
                    logging.warning("распознавание с %.1f с не удалось: %s", start, str(e)[:150] or type(e).__name__)
    except _Unavailable as e:
        logging.warning("Shazam недоступен: %s", e)
    except TimeoutError:
        logging.warning("истёк общий срок распознавания (%s с)", TOTAL_TIMEOUT)
    return None
