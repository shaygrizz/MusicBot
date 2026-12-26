"""Скачивание с YouTube: прямая ссылка, параллельная загрузка кусками, повторное использование ссылок."""

import asyncio
import io
import logging
import os
import re
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from pathlib import Path

import requests
import yt_dlp

from .. import net, paths
from .models import MAX_SIZE, SearchResult
from .urls import audio_url

PARALLEL_PARTS = 3

# Only a player challenge or rate limit pauses downloads. A single 403 can be an expired media URL.
YT_BLOCK_TTL = 120
MAX_PAUSE = 1800
_state_lock = threading.Lock()
_blocked_until = 0.0
_failures = 0
_probing = False
_reason = ""
_accepted = 0
_pauses = 0

# ролик закрыт правообладателем, страной или удалён: другие «клиенты» YouTube не помогут, но сам YouTube не блокирует
UNAVAILABLE_MARKERS = (
    "Video unavailable",
    "Private video",
    "has been removed",
    "no longer available",
    "in your country",
    "copyright",
    "has been terminated",
)

BLOCKED_MESSAGE = "YouTube временно пропущен после отказа сервиса"

# необязательный прокси для всего трафика YouTube (в том числе скачивания по прямой ссылке: она привязана к IP)
YT_PROXY = os.getenv("YT_PROXY", "").strip()


def block_youtube(seconds: float = YT_BLOCK_TTL, *, reason="Verification") -> None:
    global _blocked_until, _failures, _reason, _pauses
    with _state_lock:
        now = time.time()
        if now < _blocked_until:
            return  # same failure reported by multiple layers or concurrent callers
        _failures = min(5, _failures + 1)
        pause = min(MAX_PAUSE, seconds * 2 ** (_failures - 1))
        _blocked_until = now + pause
        _reason = reason
        _pauses += 1
    logging.warning("YouTube: %s, пауза загрузок на %d с", reason, pause)


def youtube_block_left() -> float:
    return max(0.0, _blocked_until - time.time())


def youtube_status():
    with _state_lock:
        return {
            "pause": round(youtube_block_left()),
            "reason": _reason,
            "pauses": _pauses,
            "received": _accepted,
            "probing": _probing,
            "pending": bool(_failures),
        }


def is_bot_block(message: str) -> bool:
    return "not a bot" in message.lower() or bool(
        re.search(r"(?i)\b(?:http(?: error)?[: ]+429|too many requests)\b", message)
    )


def note_refusal(message: str):
    block_youtube(reason="Verification" if "not a bot" in message.lower() else "HTTP 429")


@contextmanager
def player_request():
    """Only one real request may test recovery. Never schedule synthetic probes."""
    global _failures, _reason, _probing, _accepted
    if youtube_block_left():
        raise RuntimeError(BLOCKED_MESSAGE)
    with _extract_slots:
        with _state_lock:
            if youtube_block_left() or _probing:
                raise RuntimeError(BLOCKED_MESSAGE)
            probe = bool(_failures)
            _probing = probe
            epoch = _pauses
        try:
            yield
        except Exception as exc:
            if is_bot_block(str(exc)):
                note_refusal(str(exc))
            raise
        else:
            with _state_lock:
                _accepted += 1
                if epoch == _pauses:
                    _failures = 0
                    _reason = ""
                    if probe:
                        logging.info("YouTube: доступ к плееру восстановлен")
        finally:
            if probe:
                with _state_lock:
                    _probing = False


def is_unavailable(message: str) -> bool:
    return any(mk in message for mk in UNAVAILABLE_MARKERS)


_range_pool = ThreadPoolExecutor(12, thread_name_prefix="audio-range")


def _fetch_range(url: str, headers: dict, a: int, b: int, size: int) -> bytes:
    """Проверяем границы до чтения тела: сервер может отдать весь файл на каждый запрос."""
    proxies = {"http": YT_PROXY, "https": YT_PROXY} if YT_PROXY else None
    request_headers = {**headers, "Range": f"bytes={a}-{b}", "Accept-Encoding": "identity"}
    for attempt in range(3):
        try:
            with net.session.get(url, headers=request_headers, timeout=(5, 12), proxies=proxies, stream=True) as r:
                r.raise_for_status()
                if r.status_code != 206 or r.headers.get("Content-Range") != f"bytes {a}-{b}/{size}":
                    raise RuntimeError("сервер не подтвердил диапазон байтов")
                data = r.content
                if len(data) != b - a + 1:
                    raise requests.ConnectionError("неполный фрагмент")
                return data
        except requests.RequestException as exc:
            if attempt == 2 or (exc.response is not None and exc.response.status_code < 500):
                code = f"HTTP {exc.response.status_code}" if exc.response is not None else type(exc).__name__
                raise RuntimeError(f"ошибка загрузки фрагмента: {code}") from None
            time.sleep(0.25 * 2**attempt)


# Качество звука из YouTube: AUDIO_QUALITY=fast в .env даёт файлы примерно в 2-3 раза меньше (AAC около 48 кбит/с),
# а значит и скачивание в 2-3 раза быстрее; по умолчанию стандартное качество (AAC 128 кбит/с)
YT_AUDIO_FORMAT = (
    "bestaudio[ext=m4a][abr<=64]/bestaudio[ext=m4a]/bestaudio"
    if os.getenv("AUDIO_QUALITY", "").strip().lower() == "fast"
    else "bestaudio[ext=m4a]/bestaudio"
)


COOKIES_FILE = paths.COOKIES
FORCE_IPV4 = os.getenv("YT_FORCE_IPV4", "1") != "0"


def _cookie_input() -> tuple[str, io.StringIO | None]:
    """Give each yt-dlp instance its own cookie jar. Never write to the operator's file."""
    try:
        with COOKIES_FILE.open("rb") as source:
            raw = source.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return "oversized", None
        lines = raw.decode("utf-8-sig").splitlines()
    except FileNotFoundError:
        return "missing", None
    except (OSError, UnicodeError):
        return "unreadable", None

    rows = []
    expired = False
    now = time.time()
    for line in lines:
        line = line.removeprefix("#HttpOnly_")
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain, subdomains, path, secure, expires, name, value = fields
        if not re.fullmatch(r"\.?(?:[a-z0-9-]+\.)*youtube\.com", domain, re.I):
            continue
        if subdomains != ("TRUE" if domain.startswith(".") else "FALSE") or secure not in {"TRUE", "FALSE"}:
            continue
        if not path.startswith("/") or not name or not value or "\x00" in line:
            continue
        if expires:
            if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]+)?", expires):
                continue
            until = int(expires.split(".")[0])
            if until and until <= now:
                expired = True
                continue
            fields[4] = str(until)
        rows.append("\t".join(fields))
    if not rows:
        return ("expired" if expired else "empty" if not raw.strip() else "invalid"), None
    return "loaded", io.StringIO("# Netscape HTTP Cookie File\n" + "\n".join(rows) + "\n")


def cookies_usable() -> bool:
    return _cookie_input()[1] is not None


def cookie_status() -> str:
    """Format and expiry only. No cookie names, account details or claim of successful login."""
    return _cookie_input()[0]


def youtube_opts(opts: dict) -> dict:
    """Настройки среды для yt-dlp. Доступность конкретного ролика определяет YouTube."""
    out = dict(opts)
    _, jar = _cookie_input()
    if jar is not None:
        out["cookiefile"] = jar
    if os.getenv("YTDLP_JS_RUNTIME"):  # в образе это Node.js
        out["js_runtimes"] = {os.environ["YTDLP_JS_RUNTIME"]: {}}
    if YT_PROXY:
        out["proxy"] = YT_PROXY
    elif FORCE_IPV4:
        out["source_address"] = "0.0.0.0"
    return out


# Информация о ролике (прямая ссылка на звук) живёт несколько часов — не извлекаем её дважды
_info_cache: dict[str, tuple[float, dict]] = {}


INFO_TTL = 3 * 3600


# прогрев и предзагрузка запрашивают ссылки пачками; без ограничения YouTube быстрее решит, что мы бот, и закроет IP
_extract_slots = threading.BoundedSemaphore(max(1, int(os.getenv("YT_EXTRACT_PARALLEL", "1"))))


_info_lock = threading.Lock()
_extracting: dict[str, Future] = {}


def _yt_info(url: str) -> dict:
    url = audio_url(url)
    # Прогрев, плеер и кнопка могут одновременно запросить одну прямую ссылку.
    with _info_lock:
        job = _extracting.get(url)
        if job is None:
            _extracting[url] = job = Future()
            owner = True
        else:
            owner = False
    if not owner:
        return job.result()
    try:
        info = _extract_info(url)
        job.set_result(info)
        return info
    except BaseException as exc:
        job.set_exception(exc)
        raise
    finally:
        with _info_lock:
            _extracting.pop(url)


def _cached_info(url: str) -> dict | None:
    with _info_lock:
        hit = _info_cache.get(audio_url(url))
    if hit and time.time() - hit[0] < INFO_TTL:
        return hit[1]
    return None


def _extract_info(url: str) -> dict:
    if youtube_block_left():
        raise RuntimeError(BLOCKED_MESSAGE)
    if hit := _cached_info(url):
        return hit
    opts = youtube_opts(
        {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 12,
            "format": YT_AUDIO_FORMAT,
            "extractor_retries": 0,
        }
    )
    with player_request(), yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if "entries" in info:
        info = info["entries"][0]
    with _info_lock:
        if len(_info_cache) >= 300:
            _info_cache.pop(next(iter(_info_cache)), None)
        _info_cache[url] = (time.time(), info)
    return info


def stream_source(url: str) -> tuple[str, dict, str] | None:
    """Прямая ссылка на звук для потокового воспроизведения: (ссылка, заголовки, тип). None — потоком нельзя."""
    info = _yt_info(url)
    if not info.get("url") or info.get("protocol") not in ("https", "http"):
        return None
    ctype = "audio/mp4" if info.get("ext") == "m4a" else "audio/webm"
    return info["url"], dict(info.get("http_headers") or {}), ctype


def forget(url: str) -> None:
    """Ссылка протухла (403): в следующий раз извлечём заново."""
    with _info_lock:
        _info_cache.pop(audio_url(url), None)


async def warm(url: str) -> None:
    """Заранее достаём ссылку на звук: когда пользователь нажмёт на трек, этот шаг (2–3 с) уже сделан."""
    if "youtube.com" not in url and "youtu.be" not in url:
        return
    if youtube_block_left():
        return
    try:
        await asyncio.to_thread(_yt_info, url)
    except Exception:
        pass


def fast_audio(url: str, workdir: Path) -> tuple[Path, dict]:
    """Достаём прямую ссылку через yt-dlp и качаем несколькими потоками —
    YouTube ограничивает скорость одного соединения."""
    info = _yt_info(url)
    direct = info.get("url")
    # filesize_approx может обрезать конец песни. Для потока без точной длины используем обычный yt-dlp.
    size = info.get("filesize")
    if not direct or not size or size > MAX_SIZE * 4 or info.get("protocol") not in ("https", "http"):
        raise RuntimeError("нужна обычная загрузка")
    headers = dict(info.get("http_headers") or {})
    step = (size + PARALLEL_PARTS - 1) // PARALLEL_PARTS
    raw = workdir / f"{info['id']}.raw.{info.get('ext', 'm4a')}"
    jobs = {
        _range_pool.submit(_fetch_range, direct, headers, start, min(size, start + step) - 1, size): start
        for start in range(0, size, step)
    }
    try:
        with raw.open("wb") as out:
            for job in as_completed(tuple(jobs)):
                out.seek(jobs.pop(job))
                out.write(job.result())
        if raw.stat().st_size != size:
            raise RuntimeError("файл скачался не полностью")
    except Exception:
        for job in jobs:
            job.cancel()
        forget(url)
        raise
    if info.get("ext") == "m4a":  # DASH-контейнер -> обычный m4a, копирование без перекодирования
        out = workdir / f"{info['id']}.m4a"
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-c", "copy", "-movflags", "+faststart", str(out)],
            check=True,
            timeout=60,
        )
        raw.unlink(missing_ok=True)
        return out, info
    return raw, info


TOO_BIG = "File exceeds 50 MB"


def ytdlp_run(
    url: str, kind: str, workdir: Path, meta: SearchResult | None, extra: dict | None = None
) -> tuple[Path, dict]:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "outtmpl": str(workdir / "%(id)s.%(ext)s"),
        "max_filesize": MAX_SIZE * 4,
        "http_chunk_size": 10 * 1024 * 1024,
        "concurrent_fragment_downloads": 8,
        "skip_unavailable_fragments": False,
        "fragment_retries": 2,
        "retries": 3,
        "extractor_retries": 2,
        "socket_timeout": 20,
    }
    is_yt = "youtube.com" in url or "youtu.be" in url
    if is_yt:
        opts = youtube_opts(opts)
        opts.update(extractor_retries=0, retries=1, concurrent_fragment_downloads=3)
    if kind == "audio":
        opts["format"] = YT_AUDIO_FORMAT + "/best"
    else:
        opts["format"] = "best[filesize<48M][ext=mp4]/best[ext=mp4]/bv*[height<=720]+ba/best"
        opts["merge_output_format"] = "mp4"
        if not meta or not meta.thumb_url:
            opts["writethumbnail"] = True
            opts["postprocessors"] = [{"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"}]
    opts.update(extra or {})

    # A format without a known byte count cannot use ranges. yt-dlp can still
    # download it from the existing result, without asking the player again.
    cached = _cached_info(url) if is_yt and kind == "audio" and not extra else None
    if cached and cached.get("url") and cached.get("formats"):
        if youtube_block_left():
            raise RuntimeError(BLOCKED_MESSAGE)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.process_ie_result(deepcopy(cached), download=True)
        except Exception:
            forget(url)
            raise
    else:
        with player_request() if is_yt else nullcontext(), yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if "entries" in info:
                info = info["entries"][0]
    media = [
        p
        for p in workdir.iterdir()
        if p.is_file()
        and p.stat().st_size
        and p.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".part", ".ytdl", ".temp"}
        and ".part-" not in p.name
    ]
    if not media:
        raise RuntimeError("Не удалось получить файл")
    return media[0], info
