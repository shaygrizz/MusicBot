"""Цепочка способов скачивания и проверка результата."""

import asyncio
import logging
import shutil
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path

import yt_dlp

from .. import ffmpeg, metrics
from ..paths import DOWNLOAD_DIR
from ..providers import archive, clips
from .fallbacks import audius_download, hitmo_download, tikwm, title_fallbacks
from .media import MAX_LEADING_SILENCE, fetch_thumb, fetch_thumb_bytes, leading_silence, probe_duration, to_mp3
from .models import MAX_SIZE, Downloaded, SearchResult
from .urls import resolve_short
from .youtube import (
    ALT_YT_CLIENTS,
    BLOCKED_MESSAGE,
    TOO_BIG,
    YT_PROXY,
    block_youtube,
    cookies_usable,
    fast_audio,
    is_bot_block,
    is_unavailable,
    youtube_block_left,
    ytdlp_run,
)


def _clean_artist(info: dict) -> str:
    artist = info.get("artist") or info.get("creator") or ""
    if not artist:
        artist = (info.get("uploader") or info.get("channel") or "").removesuffix(" - Topic")
    return artist


TITLE_DURATION_GUARD = 20  # секунд: запасной источник ищет по названию и мог отдать другую запись или отрывок


def _strategies(url: str, kind: str, meta: SearchResult | None, fallbacks: bool = True, ignore_block: bool = False):
    """Способы скачивания по порядку: (имя, функция, ходит_ли_в_YouTube).
    fallbacks=False — без запасных по названию (их запускают отдельно, один раз: url="title://").
    ignore_block=True — пробуем YouTube, даже если недавно он нас блокировал (последний шанс)."""
    if url == "title://":
        yield from title_fallbacks(url, kind, meta)
        return
    if url in clips.PAGES and kind == "audio":
        yield "official clip", (lambda wd: clips.download(url, wd)), False
        return
    if url.startswith("ia://"):
        yield "archive", (lambda wd: archive.download(url, kind, wd)), False
        return
    if url.startswith("audius://"):
        yield "audius", (lambda wd: audius_download(url, kind, wd)), False
        return
    if url.startswith("hitmo://"):
        yield "hitmo", (lambda wd: hitmo_download(url, kind, wd)), False
        return
    is_yt = "youtube.com" in url or "youtu.be" in url
    if is_yt and (ignore_block or not youtube_block_left()):
        if kind == "audio" and not youtube_block_left():
            yield "parallel", (lambda wd: fast_audio(url, wd)), True
        yield "yt-dlp", (lambda wd: ytdlp_run(url, kind, wd, meta)), True
        if cookies_usable():
            # устаревшие куки дают «The page needs to be reloaded» и «Requested format is not available» у всех клиентов:
            # раньше других способов пробуем то же самое без куки, чтобы плохой cookies.txt не ломал скачивание
            yield "yt-dlp:nocookies", (lambda wd: ytdlp_run(url, kind, wd, meta, {"cookiefile": None})), True
        for client in ALT_YT_CLIENTS:
            extra = {"extractor_args": {"youtube": {"player_client": [client]}}}
            if kind == "audio":
                extra["format"] = "bestaudio/best"
            yield f"yt-dlp:{client}", (lambda wd, extra=extra: ytdlp_run(url, kind, wd, meta, extra)), True
    elif not is_yt:
        yield "yt-dlp", (lambda wd: ytdlp_run(url, kind, wd, meta)), False
        if "tiktok.com" in url:
            yield "tikwm", (lambda wd: tikwm(url, kind, wd)), False
    if fallbacks and is_yt:
        yield from title_fallbacks(url, kind, meta)


_thumb_pool = ThreadPoolExecutor(4, thread_name_prefix="thumb")


# Общий предел для всего процесса. На одну песню одновременно работают максимум два источника.
_fallback_pool = ThreadPoolExecutor(6, thread_name_prefix="fallback")
FALLBACK_DELAY = 0.35


def _attempt(run, kind, meta, thumb_bytes, by_title=False):
    workdir = DOWNLOAD_DIR / uuid.uuid4().hex
    workdir.mkdir(parents=True)
    try:
        path, info = run(workdir)
        if by_title and meta and meta.duration:
            real = probe_duration(path)
            if real and abs(real - meta.duration) > TITLE_DURATION_GUARD:
                raise RuntimeError(f"длина {real:.0f} с вместо {meta.duration} с")
        return _finish(path, info, kind, meta, workdir, thumb_bytes)
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


def _discard_late(future):
    if not future.cancelled() and future.exception() is None:
        future.result().cleanup()


def _by_title(strategies, kind, meta, thumb_bytes):
    """Если первый сервис отвечает долго, даём шанс второму. Учитываем только проверенные файлы."""
    pending = {}
    errors = []
    queue = [entry for entry in strategies if not metrics.cooldown("Backup · " + entry[0])]
    if not queue:
        raise RuntimeError("Резервные источники временно недоступны")
    started = time.monotonic()
    try:
        while queue or pending:
            if queue and len(pending) < 2:
                name, run, _ = queue.pop(0)
                job = _fallback_pool.submit(_attempt, run, kind, meta, thumb_bytes, True)
                pending[job] = (name, time.monotonic())
            delay = FALLBACK_DELAY if queue and len(pending) < 2 else None
            done, _ = wait(pending, timeout=delay, return_when=FIRST_COMPLETED)
            for job in list(pending):
                if job not in done:
                    continue
                name, sent = pending.pop(job)
                try:
                    result = job.result()
                except Exception as exc:
                    metrics.record("Backup · " + name, sent, metrics.reason(exc))
                    errors.append(f"{name}: {str(exc)[:120]}")
                    logging.info("резерв %s: %s", name, str(exc)[:120])
                    continue
                metrics.record("Backup · " + name, sent)
                logging.info("скачано способом %s за %.2f с", name, time.monotonic() - started)
                return result
    finally:
        for job in pending:
            if not job.cancel():
                job.add_done_callback(_discard_late)
    raise RuntimeError("Все способы скачивания не сработали: " + " | ".join(errors))


def _download_sync(
    url: str, kind: str, meta: SearchResult | None = None, fallbacks: bool = True, ignore_block: bool = False
) -> Downloaded:
    url = resolve_short(url)
    errors: list[str] = []
    skip_youtube = False
    blocked_before = not ignore_block and youtube_block_left() > 0  # блокировка уже была до этой загрузки
    # обложка качается одновременно со звуком, а не после него (экономит до секунды)
    thumb_bytes = _thumb_pool.submit(fetch_thumb_bytes, meta.thumb_url) if meta and meta.thumb_url else None
    strategies = _strategies(url, kind, meta, fallbacks, ignore_block)
    if url == "title://":
        return _by_title(strategies, kind, meta, thumb_bytes)
    for name, run, uses_yt in strategies:
        if uses_yt and skip_youtube:
            continue
        started = time.monotonic()
        try:
            result = _attempt(run, kind, meta, thumb_bytes)
            logging.info("скачано способом %s за %.2f с", name, time.monotonic() - started)
            return result
        except Exception as e:
            if TOO_BIG in str(e):
                raise  # другим способом файл меньше не станет
            logging.warning("способ %s не сработал: %s", name, str(e)[:200])
            errors.append(f"{name}: {str(e)[:120]}")
            if uses_yt and is_bot_block(str(e)):
                # остальные клиенты YouTube получат ту же блокировку — идём сразу дальше
                skip_youtube = True
                block_youtube()
            elif uses_yt and is_unavailable(str(e)):
                skip_youtube = True  # именно этот ролик закрыт; YouTube в целом нас не блокирует
    if blocked_before and ("youtube.com" in url or "youtu.be" in url):
        # из-за блокировки YouTube не пробовался вообще (видео, ссылка без названия): блокировка могла уже пройти,
        # поэтому один последний раз идём в него в обход флага
        errors.append(BLOCKED_MESSAGE)
        try:
            return _download_sync(url, kind, meta, False, True)
        except Exception as e:
            errors.append(f"последняя попытка: {str(e)[:160]}")
    raise RuntimeError("Все способы скачивания не сработали: " + " | ".join(errors))


def _finish(
    path: Path, info: dict, kind: str, meta: SearchResult | None, workdir: Path, thumb_bytes: Future | None = None
) -> Downloaded:
    if kind == "audio" and not info.get("_silence_checked"):
        gap = leading_silence(path)
        if gap > MAX_LEADING_SILENCE:  # пустой или «немой» файл — пробуем другой источник
            raise RuntimeError(f"в файле {gap:.0f} с тишины в начале")
    if kind == "audio" and (path.suffix.lower() not in {".m4a", ".mp3"} or path.stat().st_size > MAX_SIZE):
        # Подбираем битрейт по длине. Обычные mp3/m4a остаются без перекодирования.
        seconds = probe_duration(path) or info.get("duration") or (meta.duration if meta else 0)
        budget = MAX_SIZE * 8 * 0.97 / (1000 * seconds) if seconds else 192
        bitrate = next((rate for rate in (192, 160, 128, 112, 96, 80, 64) if rate <= budget), None)
        if not bitrate:
            raise RuntimeError(TOO_BIG)
        path = to_mp3(path, bitrate)
    if path.stat().st_size > MAX_SIZE:
        shutil.rmtree(workdir, ignore_errors=True)
        raise RuntimeError("File exceeds 50 MB: Telegram does not let bots send it")

    thumb = None
    if thumb_bytes is not None:
        try:
            data = thumb_bytes.result(timeout=0.25)
        except Exception:
            data = None
        if data:
            thumb = workdir / "cover.jpg"
            thumb.write_bytes(data)
    elif meta and meta.thumb_url:
        thumb = fetch_thumb(meta.thumb_url, workdir / "cover.jpg")
    if thumb is None:
        jpgs = [p for p in workdir.iterdir() if p.suffix.lower() == ".jpg"]
        thumb = jpgs[0] if jpgs else None

    return Downloaded(
        path=path,
        thumb=thumb,
        title=(meta.title if meta else None) or info.get("track") or info.get("title") or "Без названия",
        artist=(meta.artist if meta else None) or _clean_artist(info),
        duration=int(info.get("duration") or (meta.duration if meta else 0) or 0),
        source=info.get("extractor_key") or "web",
        workdir=workdir,
    )


async def download(
    url: str, kind: str, meta: SearchResult | None = None, fallbacks: bool = True, ignore_block: bool = False
) -> Downloaded:
    return await asyncio.to_thread(_download_sync, url, kind, meta, fallbacks, ignore_block)


def init() -> None:
    """Подготовка при запуске бота: ffmpeg в PATH и чистая папка загрузок (без хвостов прошлого запуска)."""
    ffmpeg.ensure()
    logging.info(
        "yt-dlp %s, куки YouTube: %s, прокси: %s",
        yt_dlp.version.__version__,
        "есть" if cookies_usable() else "нет",
        "да" if YT_PROXY else "нет",
    )
    shutil.rmtree(DOWNLOAD_DIR, ignore_errors=True)
    DOWNLOAD_DIR.mkdir(exist_ok=True)
