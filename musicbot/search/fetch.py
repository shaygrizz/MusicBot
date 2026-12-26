"""Подбор версий и скачивание с автоповтором."""

import asyncio
import logging
import re
import time
from dataclasses import dataclass, replace

from .. import audiocache, telegram_cache
from ..download import (
    TOO_BIG,
    Downloaded,
    SearchResult,
    audio_url,
    download,
    probe_duration,
    youtube_block_left,
)
from ..download.youtube import BLOCKED_MESSAGE
from ..paths import DOWNLOAD_DIR
from ..providers import clips
from ..textutil import BAD_VERSION_RE, core_title, flat, is_mix_cut, latin, norm, same_artist
from .engine import search
from .models import is_lazy

ARTIST_SPLIT_RE = re.compile(r"\s*(?:,|&|\+|/|\bfeat\.?|\bft\.?|\bx\b|\band\b|\bwith\b|\bи\b)\s*", re.I)
STRICT_SECONDS = 8  # обычная разница длины одной и той же записи на разных площадках
LOOSE_SECONDS, LOOSE_SHARE = 20, 0.12  # последний шаг: радиоверсия против альбомной и т.п.
MIN_TITLE_ONLY = 5  # поиск по одному названию — только для названий не короче (иначе слишком много чужих песен)


def is_youtube(url: str) -> bool:
    return "youtube.com" in url or "youtu.be" in url


def artist_names(artist: str) -> list[str]:
    """«Gorillaz, Del The Funky Homosapien» -> ["Gorillaz", "Del The Funky Homosapien"]."""
    return [a.strip() for a in ARTIST_SPLIT_RE.split(artist or "") if norm(a)]


def _artist_matches(names: list[str], r: SearchResult) -> bool:
    """Исполнитель совпадает целым именем, а не отдельным словом: иначе «the» из «Del The Funky Homosapien»
    подошло бы почти к любой песне. Имя может стоять в названии ролика («Sabrina Carpenter - Manchild (lyrics)»)
    и быть в другой азбуке («Kino» и «Кино»)."""
    text = norm(f"{r.artist} {r.title}")
    theirs = artist_names(r.artist)
    for name in names:
        n = norm(name)
        if len(n) < 4:  # «DDT», «U2», «MØ»: короткое имя ищем только среди исполнителей, не в тексте
            if any(n == norm(x) for x in theirs) or any(same_artist(name, x) for x in theirs):
                return True
        elif n in text or any(same_artist(name, x) for x in theirs):
            return True
    return False


def reject_reason(meta: SearchResult, r: SearchResult, loose: bool = False) -> str | None:
    """Почему версия не подходит (None — подходит). Каждое правило строгое; loose ослабляет только длину."""
    title = core_title(meta.title)
    want = norm(title)
    # «Vienna - Live at Nassau Coliseum…» в каталоге и «Vienna (Live at Nassau Coliseum…)» на YouTube — одна запись:
    # третье сравнение не выбрасывает скобки, поэтому версия должна совпасть целиком (Astronomyy Remix ≠ Blackbear Remix)
    if BAD_VERSION_RE.search(title) and flat(title) not in flat(r.title):
        return "другое название"
    if want and want not in norm(r.title) and latin(title) not in latin(r.title) and flat(title) not in flat(r.title):
        return "другое название"
    names = artist_names(meta.artist)
    if names and not _artist_matches(names, r):
        return "другой исполнитель"
    if not BAD_VERSION_RE.search(meta.title) and BAD_VERSION_RE.search(r.title):
        return "ремикс, кавер или другая обработка"
    if meta.duration and r.duration:
        delta = abs(r.duration - meta.duration)
        allowed = max(LOOSE_SECONDS, int(meta.duration * LOOSE_SHARE)) if loose else STRICT_SECONDS
        if delta > allowed:
            return f"длина {r.duration} с вместо {meta.duration} с"
    return None


async def resolve(
    meta: SearchResult, exclude: set[str] | None = None, limit: int = 4, why: list | None = None
) -> list[SearchResult]:
    """Скачиваемые версии нужного трека, лучшие первыми. Ищет от точного к широкому и останавливается,
    как только нашлась подходящая версия:
      1. главный исполнитель + название («Gorillaz Clint Eastwood»: с гостями в запросе YouTube Music
         не показывает альбомную версию);
      2. все исполнители + название;
      3. одно название (исполнитель на площадке записан иначе), проверка исполнителя остаётся строгой;
      4. полный поиск со всеми источниками;
      5. те же результаты с мягкой проверкой длины (радиоверсия против альбомной); такие версии помечены loose,
         и после скачивания длина файла сверяется с длиной самой версии.
    В why (если передан) складываются лучшие отвергнутые версии с причиной — для диагностики."""
    exclude = exclude or set()
    if is_mix_cut(meta.title):  # длина «- Mixed» в каталоге — длина куска в миксе, сравнивать её нельзя
        meta = replace(meta, duration=0)
    title = core_title(meta.title)  # «Draw You Out - From The Hunger Games…» ищем и сравниваем как «Draw You Out»
    names = artist_names(meta.artist)
    main = names[0] if names else ""
    queries = [f"{main} {title}", f"{meta.artist} {title}"]
    if len(norm(title)) >= MIN_TITLE_ONLY:
        queries.append(title)
    queries = list(dict.fromkeys(q.strip() for q in queries if q.strip()))
    if not queries:
        return []
    pool: dict[str, SearchResult] = {}
    blocked = bool(youtube_block_left())

    def usable(r: SearchResult) -> bool:
        return r.url not in exclude and not is_lazy(r.url) and not (blocked and is_youtube(r.url))

    def strict() -> list[SearchResult]:
        good = [r for r in pool.values() if reject_reason(meta, r) is None]
        good.sort(key=lambda r: abs(r.duration - meta.duration) if (meta.duration and r.duration) else 999)
        return good[:limit]

    partial: list[str] = []  # запросы, на которые YouTube Music не успел ответить (выдача неполная)

    async def collect(query: str, fast: bool, fresh: bool = False) -> None:
        out = await search(query, 10, fast_only=fast, fresh=fresh)
        if out.partial and fast and not fresh:
            partial.append(query)
        for r in out.results:
            if usable(r):
                pool.setdefault(r.url, r)

    # Быстрый режим ищет прямые ссылки только на YouTube. Во время блокировки
    # сразу используем все источники и не тратим время на повторные запросы к нему.
    if not blocked:
        for query in queries:
            await collect(query, fast=True)
            if good := strict():
                return good
    await collect(queries[0], fast=False)  # медленные источники: yt-dlp, SoundCloud
    if good := strict():
        return good
    # выдача была неполной из-за медленного ответа, а не потому, что песни нет: повторяем мимо кэша
    for query in partial[:2]:
        await collect(query, fast=True, fresh=True)
        if good := strict():
            return good
    loose = [replace(r, loose=True) for r in pool.values() if reject_reason(meta, r, loose=True) is None]
    loose.sort(key=lambda r: abs(r.duration - meta.duration) if (meta.duration and r.duration) else 999)
    if loose:
        logging.info(
            "версия для %s - %s найдена с мягкой проверкой длины: %s с", meta.artist, meta.title, loose[0].duration
        )
        return loose[:limit]
    # ничего не подошло: пишем, что было в выдаче и почему не подошло, — по логу видно причину
    tried = sorted(pool.values(), key=lambda r: reject_reason(meta, r) == "другое название")[:3]  # сначала близкие
    reasons = [(r, reject_reason(meta, r) or "") for r in tried]
    if why is not None:
        why.extend(reasons)
    logging.info(
        "версия не найдена: %s - %s (%s с); %s",
        meta.artist,
        meta.title,
        meta.duration,
        "; ".join(f"{r.artist} - {r.title} ({r.duration} с): {reason}" for r, reason in reasons) or "выдача пуста",
    )
    return []


DURATION_GUARD = 20  # секунд: на столько настоящая длина файла может отличаться от известной длительности песни


async def _wrong_length(d, meta: SearchResult) -> bool:
    if not meta.duration:
        return False
    real = await asyncio.to_thread(probe_duration, d.path)
    return bool(real) and abs(real - meta.duration) > DURATION_GUARD


@dataclass
class _Flight:
    task: asyncio.Task[Downloaded]
    waiters: int = 0


_inflight: dict[tuple, _Flight] = {}


def _discard(task: asyncio.Task[Downloaded]) -> None:
    if not task.cancelled() and task.exception() is None:
        task.result().cleanup()


async def fetch_audio(url: str, meta: SearchResult | None) -> Downloaded:
    """Бот, плеер и плейлисты делят одну загрузку. Каждый получает свою рабочую папку."""
    url = audio_url(url)
    key = (url, meta.artist, meta.title, meta.duration) if meta else (url,)
    flight = _inflight.get(key)
    if flight is None:
        flight = _Flight(asyncio.create_task(_load_audio(url, meta)))
        _inflight[key] = flight
    flight.waiters += 1

    def release(claimed=False):
        flight.waiters -= 1
        if not flight.waiters:
            _inflight.pop(key)
            if not claimed:
                flight.task.add_done_callback(_discard)

    try:
        d = await asyncio.shield(flight.task)
    except BaseException:
        release()
        raise
    if flight.waiters == 1:
        release(claimed=True)
        return d
    # Пока копируется файл, исходная папка нужна даже при отмене этого запроса.
    copy = asyncio.create_task(asyncio.to_thread(audiocache.clone, d, DOWNLOAD_DIR))
    copy.add_done_callback(lambda _: release())
    try:
        return await asyncio.shield(copy)
    except asyncio.CancelledError:
        copy.add_done_callback(_discard)
        raise


async def _load_audio(url: str, meta: SearchResult | None) -> Downloaded:
    start = time.monotonic()
    hit = await asyncio.to_thread(audiocache.get, url, DOWNLOAD_DIR)
    if (
        hit
        and meta
        and meta.duration
        and hit.duration
        and abs(meta.duration - hit.duration) > DURATION_GUARD
        and not is_mix_cut(meta.title)
    ):
        hit.cleanup()
        hit = None
    if hit is not None:
        if meta and meta.title:
            hit.title, hit.artist = meta.title, meta.artist or hit.artist
        logging.info("аудио: диск, %.3f с", time.monotonic() - start)
        return hit
    d = await _recover_or_fetch(url, meta)
    await asyncio.to_thread(audiocache.put, [url, d.origin], d)
    logging.info("аудио: %s, %.2f с", d.source, time.monotonic() - start)
    return d


RESTORE_HEAD_START = 0.25
_late_downloads: set[asyncio.Task] = set()


def _release_late(task: asyncio.Task) -> None:
    _late_downloads.discard(task)
    if not task.cancelled() and task.exception() is None and task.result() is not None:
        task.result().cleanup()


async def _recover_or_fetch(url: str, meta: SearchResult | None) -> Downloaded:
    """If Telegram is slow during a player pause, start backups before its timeout."""
    if not (youtube_block_left() and (is_youtube(url) or is_lazy(url))):
        hit = await telegram_cache.restore(url, meta, DOWNLOAD_DIR)
        return hit if hit is not None else await _fetch_audio(url, meta)

    recovery = asyncio.create_task(telegram_cache.restore(url, meta, DOWNLOAD_DIR))
    pending = {recovery}
    try:
        done, _ = await asyncio.wait(pending, timeout=RESTORE_HEAD_START)
        if done:
            pending.remove(recovery)
            hit = recovery.result()
            return hit if hit is not None else await _fetch_audio(url, meta)

        providers = asyncio.create_task(_fetch_audio(url, meta))
        pending.add(providers)
        error = None
        while pending:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in (recovery, providers):
                if task not in done:
                    continue
                pending.remove(task)
                try:
                    hit = task.result()
                except Exception as exc:
                    error = exc
                    continue
                if hit is not None:
                    return hit
        raise error or RuntimeError(BLOCKED_MESSAGE)
    finally:
        # Cancelling asyncio.to_thread cannot stop a running download. Retain
        # ownership of the task so its late file is always cleaned up.
        for task in pending:
            _late_downloads.add(task)
            task.add_done_callback(_release_late)


async def _fetch_audio(url: str, meta: SearchResult | None) -> "Downloaded":
    """Не получилось по выбранной ссылке — пробует другие версии того же трека,
    и только потом запасные источники (SoundCloud, dydki). Ссылка без метаданных качается как есть."""
    if url in clips.PAGES:
        # Never pass a different edit to the generic song resolver or store it under the album URL.
        return await download(url, "audio", clips.PAGES[url].track(), fallbacks=False)
    if meta is None or not meta.title:
        return await download(url, "audio", meta)
    if is_mix_cut(meta.title):
        # «Monument [True Electric] - Mixed»: в каталоге длина куска из микса, на YouTube та же запись целиком.
        # Длину не сравниваем, совпасть по-прежнему должны название и исполнитель
        meta = replace(meta, duration=0)

    tried: set[str] = set()
    last: Exception | None = None
    candidates: list[SearchResult] = []
    if not is_lazy(url):
        candidates.append(
            SearchResult(
                id="",
                title=meta.title,
                artist=meta.artist,
                duration=meta.duration,
                url=url,
                thumb_url=meta.thumb_url,
                source=meta.source,
            )
        )
    first_round = True
    while True:
        for cand in candidates:
            tried.add(cand.url)
            if is_youtube(cand.url) and youtube_block_left():
                last = RuntimeError(BLOCKED_MESSAGE)
                continue
            try:
                d = await download(cand.url, "audio", cand if cand.url != url else meta, fallbacks=False)
            except Exception as e:
                if TOO_BIG in str(e):
                    raise
                last = e
                logging.info("версия не скачалась (%s): %s", cand.url, str(e)[:120])
                continue
            # скачалась другая песня: отбрасываем, а не подписываем чужое правильным названием.
            # Версию, принятую с мягкой проверкой длины, сверяем с её собственной длиной, а не с каталогом
            if await _wrong_length(d, cand if cand.loose else meta):
                logging.info("версия отброшена: длина файла не совпадает с %s с (%s)", meta.duration, cand.url)
                last = RuntimeError("длительность файла не совпадает с песней")
                d.cleanup()
                continue
            d.title, d.artist = meta.title, meta.artist or d.artist  # название и исполнитель из каталога
            d.origin = cand.url  # под этой ссылкой файл тоже попадёт в кэш
            return d
        if not first_round:
            break
        first_round = False
        if youtube_block_left():
            break  # другие версии нашлись бы тоже на YouTube; запасные источники ищут по названию сами
        try:
            candidates = await resolve(meta, tried, 3)
        except Exception as exc:
            last = exc
            logging.info("подбор версий не удался, пробуем по названию: %s", str(exc)[:120])
            break
        if not candidates:
            break
    fallback_error: Exception | None = None
    try:  # запасные источники ищут по названию: хвост каталога («- From …», «+ …») им только мешает
        d = await download("title://", "audio", replace(meta, title=core_title(meta.title)))
        if await _wrong_length(d, meta):
            d.cleanup()
            raise RuntimeError("длительность файла не совпадает с песней")
        d.title, d.artist = meta.title, meta.artist or d.artist
        return d
    except Exception as e:
        fallback_error = e
    # Direct third-party links may still work. Never override the YouTube pause.
    final = []
    if youtube_block_left() and (is_lazy(url) or is_youtube(url)):
        if last is None:
            last = RuntimeError(BLOCKED_MESSAGE)
        try:
            matches = await resolve(meta, tried, 3)
            final = [c.url for c in matches if not is_youtube(c.url) and c.url not in tried and not c.loose]
        except Exception as e:
            logging.info("другие площадки недоступны: %s", str(e)[:100])
    for link in final[:2]:
        try:
            d = await download(link, "audio", meta, fallbacks=False)
            if not await _wrong_length(d, meta):
                d.title, d.artist = meta.title, meta.artist or d.artist
                d.origin = link
                return d
            d.cleanup()
        except Exception as e:
            last = e
    if TOO_BIG in str(fallback_error):
        raise fallback_error
    # в ошибке обе причины: почему не скачалось с YouTube и почему не помогли запасные источники
    raise RuntimeError(
        f"{last}; запасные источники: {fallback_error}" if last else str(fallback_error)
    ) from fallback_error
