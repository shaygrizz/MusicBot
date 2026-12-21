"""Веб-часть для Telegram Mini App: страница-дашборд и API с проверкой подписи Telegram."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path
from urllib.parse import parse_qsl

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile
from aiohttp import ClientSession, ClientTimeout, web

from .. import __version__, audiocache, charts, db, download, favcache, net, paths, recordings, search, texts
from .. import favorites as favlib  # внутри make_app есть обработчик с именем favorites
from ..download import Downloaded, SearchResult
from ..download.youtube import YT_PROXY
from ..providers import clips
from ..search import fetch as fetch_mod
from ..search import lrclib
from ..textutil import core_title, latin, norm, same_artist

INDEX = Path(__file__).parent / "static" / "index.html"
INITDATA_MAX_AGE = 24 * 3600  # старше суток подпись не принимаем
RECS_TTL = 6 * 3600
_recs_cache: dict[int, tuple[float, list]] = {}


def validate_init_data(init_data: str, bot_token: str, max_age: int = INITDATA_MAX_AGE) -> dict:
    """Проверка подписи Telegram WebApp initData по официальной схеме:
    secret = HMAC_SHA256("WebAppData", bot_token); hash = HMAC_SHA256(secret, data_check_string)."""
    params = dict(parse_qsl(init_data, keep_blank_values=True))
    received = params.pop("hash", None)
    if not received:
        raise ValueError("нет hash")
    check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received.lower()):
        raise ValueError("неверная подпись")
    try:
        age = time.time() - int(params.get("auth_date", "0"))
    except ValueError:
        raise ValueError("плохая auth_date")
    if age > max_age or age < -60:
        raise ValueError("данные устарели")
    user = json.loads(params.get("user", "null"))
    if not user or "id" not in user:
        raise ValueError("нет пользователя")
    return user


def _get_json(url: str):
    return net.get_json(url)


def _script(text: str) -> str:
    """Основной алфавит названия: cyr, lat или other (иероглифы, арабица и прочее); пустая строка, если букв нет."""
    count = {"cyr": 0, "lat": 0, "other": 0}
    for ch in text:
        if ch.isalpha():
            o = ord(ch)
            count["cyr" if 0x400 <= o <= 0x52F else "lat" if o < 0x250 else "other"] += 1
    best = max(count, key=count.get)
    return best if count[best] else ""


def _allowed_scripts(taste: list[tuple[str, float]]) -> set[str] | None:
    """Алфавиты, в которых человек уже слушает (не меньше 15% веса вкуса); похожих исполнителей в остальных не
    предлагаем: слушающему русский рэп не приходят иероглифы. None — вкуса нет, фильтровать нечем."""
    weight: dict[str, float] = {}
    for name, w in taste:
        if sc := _script(name):
            weight[sc] = weight.get(sc, 0) + w
    total = sum(weight.values())
    return {sc for sc, w in weight.items() if w >= 0.15 * total} if total else None


def _script_ok(name: str, allowed: set[str] | None) -> bool:
    return allowed is None or _script(name) in ("", *allowed)


def _deezer_recs(artists: list[str], allowed: set[str] | None = None, blocked: set[str] = frozenset()) -> list[dict]:
    """Рекомендации: у любимых исполнителей находим похожих и берём их главный трек."""
    out, seen = [], {a.lower() for a in artists} | blocked
    for name in artists:
        try:
            found = _get_json("https://api.deezer.com/search/artist?limit=1&q=" + urllib.parse.quote(name))
            if not found.get("data"):
                continue
            related = _get_json(f"https://api.deezer.com/artist/{found['data'][0]['id']}/related?limit=6")
            for rel in related.get("data", []):
                if rel["name"].lower() in seen or not _script_ok(rel["name"], allowed):
                    continue
                seen.add(rel["name"].lower())
                top = _get_json(f"https://api.deezer.com/artist/{rel['id']}/top?limit=1").get("data", [])
                if top:
                    out.append(
                        {
                            "artist": rel["name"],
                            "title": top[0]["title"],
                            "duration": int(top[0].get("duration") or 0),
                            "cover": (top[0].get("album") or {}).get("cover_medium", ""),
                            "because": name,
                            "auto": True,
                        }
                    )
        except Exception as e:
            logging.info("рекомендации для %s: %s", name, str(e)[:80])
    return out[:10]


def _deezer_chart() -> list[dict]:
    data = _get_json("https://api.deezer.com/chart/0/tracks?limit=10").get("data", [])
    return [
        {
            "artist": t["artist"]["name"],
            "title": t["title"],
            "duration": int(t.get("duration") or 0),
            "cover": (t.get("album") or {}).get("cover_medium", ""),
            "because": "",
            "auto": True,
        }
        for t in data
    ]


# Пока у человека нет вкуса (новый пользователь), волна и рекомендации идут от этих исполнителей на его языке.
# Мировой чарт Deezer для этого не годится: в нём бывают песни любой страны, например бразильские хиты.
SEED_ARTISTS = {
    "ru": ["Макс Корж", "Скриптонит", "Монеточка", "Баста", "Zivert", "Мот", "Нервы", "Земфира"],
    "it": [
        "Måneskin",
        "Sfera Ebbasta",
        "Marco Mengoni",
        "Mahmood",
        "Annalisa",
        "Elodie",
        "Fabri Fibra",
        "Laura Pausini",
    ],
    "en": [
        "The Weeknd",
        "Dua Lipa",
        "Coldplay",
        "Billie Eilish",
        "Imagine Dragons",
        "Ed Sheeran",
        "Taylor Swift",
        "Queen",
    ],
}


def _seed_taste(lang: str) -> list[tuple[str, int]]:
    return [(a, 1) for a in SEED_ARTISTS.get(lang) or SEED_ARTISTS["en"]]


async def _recs(user_id: int, lang: str, country: str = "US") -> list[dict]:
    cached = _recs_cache.get(user_id)
    if cached and time.time() - cached[0] < RECS_TTL:
        return cached[1]
    blocked = await db.disliked_artists(user_id)
    taste = [(a, w) for a, w in await db.taste_artists(user_id) if a.lower() not in blocked]
    artists = [a for a, _ in taste[:3]]
    if not artists:
        chart = await asyncio.to_thread(charts.country_chart, country)  # новичку: что слушают в его стране
        top = [t for t in chart[:30] if t["artist"].lower() not in blocked]
        if top:
            recs = random.sample(top, min(10, len(top)))
            _recs_cache[user_id] = (time.time(), recs)
            return recs
        taste = _seed_taste(lang)
        artists = random.sample([a for a, _ in taste], 3)
    recs = await asyncio.to_thread(_deezer_recs, artists, _allowed_scripts(taste), blocked)
    if not recs:
        try:
            recs = await asyncio.to_thread(_deezer_chart)  # последнее средство, если Deezer не отдал похожих
        except Exception:
            recs = []
    _recs_cache[user_id] = (time.time(), recs)
    return recs


WAVE_BATCH = 10
WAVE_RELATED_CHANCE = 0.3  # как часто вместо любимого исполнителя берём похожего: чем больше, тем дальше от вкуса
WAVE_RELATED_TAKE = 6  # из списка похожих Deezer берём только самых близких
WAVE_BUDGET = (
    8  # секунд на сборку партии: Deezer отвечает по одному запросу на песню, медленный ответ не должен вешать страницу
)
_dz_artist: dict[str, int | None] = {}  # имя исполнителя -> id в Deezer (чтобы не искать заново)
_dz_related: dict[int, list[dict]] = {}


def _dz_artist_id(name: str) -> int | None:
    key = name.lower()
    if key not in _dz_artist:
        found = _get_json("https://api.deezer.com/search/artist?limit=1&q=" + urllib.parse.quote(name)).get("data")
        _dz_artist[key] = found[0]["id"] if found else None
    return _dz_artist[key]


def _wave_track(t: dict, because: str) -> dict:
    return {
        "artist": t["artist"]["name"] if t.get("artist") else because,
        "title": t["title"],
        "duration": int(t.get("duration") or 0),
        "cover": (t.get("album") or {}).get("cover_medium", ""),
        "because": because,
        "auto": True,
    }


def _song_index(songs) -> dict[str, list[str]]:
    """Песни (исполнитель, название) -> название без пометок версии -> исполнители, у которых оно есть."""
    index: dict[str, list[str]] = {}
    for artist, title in songs:
        index.setdefault(norm(core_title(title)), []).append(latin(artist))
    return index


def _known_song(index: dict[str, list[str]], artist: str, title: str) -> bool:
    """Эта песня уже есть в index в любой версии записи: «Song», «Song (Radio Edit)», «Song - Remastered 2011»,
    «Song (feat. X)» совпадают. Исполнитель сверяется нестрого: в избранном он бывает «A, B», а в Deezer просто «A».
    Точный ключ избранного для этого узок: волна включала любимую песню другой версией."""
    who = latin(artist)
    return any(not who or not other or who in other or other in who for other in index.get(norm(core_title(title)), []))


def _chart_wave(country: str, seen: set[str], skipped: set[str], n: int, avoid: dict[str, list[str]]) -> list[dict]:
    """Партия волны для человека без вкуса: песни чарта его страны вперемешку, без уже игравших и пропущенных."""
    chart = list(charts.country_chart(country)[:40])
    random.shuffle(chart)
    out = []
    for t in chart:
        if len(out) >= n:
            break
        if (
            t["artist"].lower() in skipped
            or db.fav_key(t["artist"], t["title"]) in seen
            or _known_song(avoid, t["artist"], t["title"])
        ):
            continue
        seen.add(db.fav_key(t["artist"], t["title"]))
        out.append(dict(t))
    return out


def _deezer_wave(
    taste: list[tuple[str, int]],
    seen: set[str],
    skipped: set[str],
    n: int = WAVE_BATCH,
    avoid: dict[str, list[str]] | None = None,
) -> list[dict]:
    """Партия песен для «Моей волны»: чаще берём любимого исполнителя, иногда (WAVE_RELATED_CHANCE) похожего на него.
    Пропущенные исполнители в этой сессии выпадают, уже игравшие песни не повторяются; avoid — _song_index песен,
    которые человек уже выбрал сам (избранное, недавнее): их не предлагаем ни в какой версии."""
    avoid = {k: list(v) for k, v in (avoid or {}).items()}
    pool = [(a, w) for a, w in taste if a.lower() not in skipped]
    allowed = _allowed_scripts(taste)
    out: list[dict] = []
    if not pool:
        chart = _deezer_chart()
        random.shuffle(chart)
        return [
            t
            for t in chart
            if db.fav_key(t["artist"], t["title"]) not in seen and not _known_song(avoid, t["artist"], t["title"])
        ][:n]
    deadline = time.monotonic() + WAVE_BUDGET
    for _ in range(n * 2):  # с запасом: часть попыток не даст новой песни
        if len(out) >= n or time.monotonic() > deadline:
            break
        name = random.choices([a for a, _ in pool], weights=[w for _, w in pool])[0]
        try:
            aid = _dz_artist_id(name)
            if aid is None:
                continue
            if random.random() < WAVE_RELATED_CHANCE:
                if aid not in _dz_related:
                    _dz_related[aid] = _get_json(f"https://api.deezer.com/artist/{aid}/related?limit=12").get(
                        "data", []
                    )
                related = [
                    r
                    for r in _dz_related[aid][:WAVE_RELATED_TAKE]
                    if r["name"].lower() not in skipped and _script_ok(r["name"], allowed)
                ]
                if related:
                    rel = random.choice(related)
                    aid, name = rel["id"], rel["name"]
            top = _get_json(f"https://api.deezer.com/artist/{aid}/top?limit=25").get("data", [])
        except Exception as e:
            logging.info("волна: %s: %s", name, str(e)[:80])
            continue
        fresh = [
            t
            for t in top
            if db.fav_key(t["artist"]["name"], t["title"]) not in seen
            and not _known_song(avoid, t["artist"]["name"], t["title"])
        ]
        if fresh:
            track = _wave_track(random.choice(fresh[:12]), name)
            seen.add(db.fav_key(track["artist"], track["title"]))  # в одной партии одна песня не встречается дважды
            avoid.update(_song_index([(track["artist"], track["title"])]))  # и другой её версией тоже
            out.append(track)
    return out


AVATAR_DIR = paths.AVATARS
ADMINS = {int(x) for x in os.getenv("ADMIN_USERS", "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()}
AVATAR_MAX = 20 * 1024 * 1024
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,40}$")


def _clean_name(raw) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", "", str(raw or ""))
    return re.sub(r"\s+", " ", name).strip()[:30]


def _make_avatar(data: bytes, dest: Path, w: int = 256, h: int = 256, q: int = 4) -> None:
    """Любая картинка (jpeg, png, webp…) -> JPEG w x h с обрезкой по центру; метаданные отбрасываются."""
    tmp = dest.with_suffix(".in")
    tmp.write_bytes(data)
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(tmp),
                "-vf",
                f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},format=yuvj420p",
                "-frames:v",
                "1",
                "-q:v",
                str(q),
                "-map_metadata",
                "-1",
                str(dest),
            ],
            check=True,
            timeout=30,
            capture_output=True,
        )
    finally:
        tmp.unlink(missing_ok=True)
    if not dest.exists() or dest.stat().st_size == 0:
        raise RuntimeError("не удалось обработать картинку")


STORE_TTL = 15 * 60  # столько живут найденные версии и скачанные файлы
MAX_PARALLEL = 3
versions: dict[str, tuple[int, float, SearchResult]] = {}  # vid -> (user_id, время, результат поиска)
files: dict[str, tuple[int, float, str, Downloaded]] = {}  # токен -> (user_id, время, vid, файл)
streams: dict[str, tuple[int, float, str]] = {}  # токен потока -> (user_id, время, vid)
played: set[str] = set()  # токены, по которым прослушивание уже записано
play_ids: dict[str, int] = {}  # токен -> id записи в plays (страница по нему присылает, сколько песни послушали)
proxied: set[str] = set()  # потоки, начатые через прокси YouTube
inflight: dict[tuple[int, str], asyncio.Task] = {}
_sem: asyncio.Semaphore | None = None
_bg_sem: asyncio.Semaphore | None = None


def _norm_full(s: str) -> str:
    return re.sub(r"[\W_]+", "", s.lower())


def _purge() -> None:
    now = time.time()
    for k in [k for k, (_, ts, _) in versions.items() if now - ts > STORE_TTL]:
        versions.pop(k, None)
    for k in [k for k, (_, ts, _, _) in files.items() if now - ts > STORE_TTL]:
        files.pop(k)[3].cleanup()
        played.discard(k)
        play_ids.pop(k, None)
    for k in [k for k, (_, ts, _) in streams.items() if now - ts > STORE_TTL]:
        streams.pop(k, None)
        played.discard(k)
        proxied.discard(k)


def _ready_file(uid: int, vid: str) -> tuple[str, Downloaded] | None:
    now = time.time()
    for tok, (u, ts, v, d) in files.items():
        if u == uid and v == vid and now - ts <= STORE_TTL and d.path.exists():
            files[tok] = (u, now, v, d)  # отдали ссылку - срок отсчитывается заново, иначе она истекла бы через секунды
            return tok, d
    return None


async def _get_file(uid: int, vid: str, r: SearchResult, background: bool = False) -> tuple[str, Downloaded]:
    """Скачивает версию (один раз на пользователя и версию), возвращает токен файла.
    Одновременные запросы (предзагрузка, «Play», «Save file») ждут одну и ту же загрузку."""
    ready = _ready_file(uid, vid)
    if ready:
        return ready

    async def job() -> tuple[str, Downloaded]:
        global _sem, _bg_sem
        _sem = _sem or asyncio.Semaphore(MAX_PARALLEL)
        _bg_sem = _bg_sem or asyncio.Semaphore(MAX_PARALLEL - 1)
        if (
            background
        ):  # заранее подгружаемые песни (волна) занимают не все места: выбранная пользователем не встаёт в их очередь
            async with _bg_sem, _sem:
                d = await search.fetch_audio(r.url, r)
        else:
            async with _sem:
                d = await search.fetch_audio(r.url, r)
        tok = secrets.token_urlsafe(18)
        files[tok] = (uid, time.time(), vid, d)
        return tok, d

    key = (uid, vid)
    task = inflight.get(key)
    if task is None:
        task = asyncio.create_task(job())
        inflight[key] = task
        task.add_done_callback(lambda _t: inflight.pop(key, None))
    return await asyncio.shield(task)  # отмена одного запроса не обрывает загрузку для остальных


def _track_source(artist: str, title: str, duration: int, url: str) -> str:
    """Ссылка, по которой /api/track качает песню: ролик YouTube или «ленивая» ссылка; остальное ищется по названию."""
    if url in clips.PAGES:
        return url
    return url if YT_WATCH_RE.match(url) or url.startswith("lazy://") else search.lazy_for(artist, title, duration)


def _heard_version(
    uid: int, vid: str, artist: str, title: str, duration: int, body: dict
) -> tuple[str, Downloaded | None]:
    """Откуда взята песня, которую человек слушает или смотрит в шторке: (ссылка источника, скачанный файл, если он ещё
    лежит в памяти сервера). Для версии из шторки это её собственная ссылка, для песни плеера и волны — та же, по которой
    её скачал /api/track."""
    version = versions.get(vid)
    if version and version[0] == uid:
        src = version[2].url
    else:
        src = _track_source(artist, title, duration, str(body.get("url") or ""))
        vid = "track:" + src
    ready = _ready_file(uid, vid)
    return src, ready[1] if ready else None


async def _prefetch_version(uid: int, vid: str, r: SearchResult) -> None:
    """Шторка открыта: первую версию начинаем качать сразу, к нажатию «Play» она уже на диске или в пути."""
    try:
        await _get_file(uid, vid, r)
    except Exception as e:
        logging.info("webapp: предзагрузка версии не удалась %s: %s", r.url, str(e)[:120])


YT_WATCH_RE = re.compile(r"^https://www\.youtube\.com/watch\?v=[\w-]{11}$")


def _is_youtube(url: str) -> bool:
    return "youtube.com" in url or "youtu.be" in url


def _finish_streamed(raw: Path, r: SearchResult) -> None:
    """Песня, целиком прошедшая через поток: перепаковываем как обычную загрузку, проверяем длину и кладём в кэш."""
    workdir = paths.DOWNLOAD_DIR / f"st-{secrets.token_hex(5)}"
    workdir.mkdir(parents=True)
    try:
        out = workdir / f"{r.id or 'track'}.m4a"
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-c", "copy", "-movflags", "+faststart", str(out)]
        subprocess.run(cmd, check=True, timeout=60)
        real = download.probe_duration(out)
        if r.duration and real and abs(real - r.duration) > fetch_mod.DURATION_GUARD:
            logging.info("webapp: поток не сохранён — длина %s с вместо %s с (%s)", int(real), r.duration, r.url)
            return
        thumb = download.fetch_thumb(r.thumb_url, workdir / "cover.jpg") if r.thumb_url else None
        d = Downloaded(
            path=out,
            thumb=thumb,
            title=r.title,
            artist=r.artist,
            duration=int(real or r.duration),
            source="Youtube",
            workdir=workdir,
        )
        audiocache.put([r.url], d)
    finally:
        raw.unlink(missing_ok=True)
        shutil.rmtree(workdir, ignore_errors=True)


async def _keep_streamed(raw: Path, r: SearchResult) -> None:
    try:
        await asyncio.to_thread(_finish_streamed, raw, r)
    except Exception as e:
        logging.info("webapp: поток не сохранён в кэш %s: %s", r.url, str(e)[:120])
        raw.unlink(missing_ok=True)


_client: "ClientSession | None" = None


def _http() -> "ClientSession":
    global _client
    if _client is None or _client.closed:
        _client = ClientSession(timeout=ClientTimeout(total=None, sock_connect=10, sock_read=30))
    return _client


def make_app(bot: Bot | None, bot_token: str, bot_username: str, allowed: set[int]) -> web.Application:
    async def authed_user(request: web.Request) -> dict:
        try:
            user = validate_init_data(request.headers.get("X-Init-Data", ""), bot_token)
        except Exception as e:
            logging.info("webapp: отказ в доступе (%s)", e)
            raise web.HTTPUnauthorized(text="unauthorized")
        if allowed and user["id"] not in allowed:
            raise web.HTTPForbidden(text="forbidden")
        try:
            lang = await db.get_lang(user["id"])
        except Exception:
            lang = None  # язык не причина отказывать в запросе
        texts.use(lang or texts.guess(user.get("language_code")))  # сообщения бота, отправленные из этого запроса
        return user

    async def index(_: web.Request):
        return web.FileResponse(INDEX, headers={"Cache-Control": "no-store"})

    async def admin_page(_: web.Request):
        return web.FileResponse(INDEX.with_name("admin.html"), headers={"Cache-Control": "no-store"})

    async def admin_only(request: web.Request) -> dict:
        """Админка: только Telegram ID из ADMIN_USERS; остальным 404, чтобы не было понятно, что она есть."""
        try:
            user = validate_init_data(request.headers.get("X-Init-Data", ""), bot_token)
        except Exception:
            raise web.HTTPNotFound()
        if user["id"] not in ADMINS:
            raise web.HTTPNotFound()
        return user

    async def admin_overview(request: web.Request):
        await admin_only(request)
        try:  # дни на графике считаются по часам админа
            tz = max(-14 * 60, min(14 * 60, int(request.query["tzo"])))
        except (KeyError, ValueError):
            tz = None
        return web.json_response(await db.admin_overview(tz))

    async def admin_user(request: web.Request):
        await admin_only(request)
        try:
            uid = int(request.query.get("id", ""))
        except ValueError:
            raise web.HTTPBadRequest(text="bad id")
        return web.json_response(await db.admin_user(uid))

    async def dashboard(request: web.Request):
        user = await authed_user(request)
        try:  # смещение часов телефона от UTC в минутах: дни считаются по времени человека, а не сервера
            tz = max(-14 * 60, min(14 * 60, int(request.query["tzo"])))
        except (KeyError, ValueError):
            tz = None
        # мини-апп открыли: человек виден в админке с именем из Telegram, даже если боту он не писал
        name = " ".join(filter(None, (user.get("first_name"), user.get("last_name"))))
        await db.touch_user(user["id"], name, via="app")
        data = await db.dashboard(user["id"], tz)
        data["user"] = {"id": user["id"], "name": user.get("first_name", "")}
        profile = await db.get_profile(user["id"])
        data["profile"] = {
            "name": profile["name"],
            "tg_name": user.get("first_name", ""),
            "avatar": f"/avatar/{profile['avatar_token']}" if profile["avatar_token"] else None,
            "bg": f"/avatar/{profile['bg_token']}" if profile["bg_token"] else None,
            "lang": texts.current(),  # выбранный язык, а если не выбирал, то язык интерфейса Telegram
        }
        data["favorites"] = await db.fav_list(user["id"])
        favcache.spawn(favcache.backfill(user["id"], data["favorites"]))  # то, чего нет на диске, догружается в фоне
        data["bot"] = bot_username
        return web.json_response(data)

    async def set_profile(request: web.Request):
        """Имя, под которым дашборд встречает пользователя."""
        user = await authed_user(request)
        name = _clean_name((await request.json()).get("name"))
        if not name:
            raise web.HTTPBadRequest(text="empty name")
        await db.set_display_name(user["id"], name)
        return web.json_response({"name": name})

    async def set_lang(request: web.Request):
        """Язык бота и мини-аппа: один на пользователя, хранится в базе."""
        user = await authed_user(request)
        lang = str((await request.json()).get("lang", ""))
        if lang not in texts.LANGS:
            raise web.HTTPBadRequest(text="bad lang")
        await db.set_lang(user["id"], lang)
        return web.json_response({"lang": lang})

    async def upload_avatar(request: web.Request):
        """Фото профиля: принимаем картинку, приводим к квадрату 256x256 JPEG."""
        user = await authed_user(request)
        data = await request.read()
        if not data or len(data) > AVATAR_MAX:
            raise web.HTTPBadRequest(text="bad size")
        AVATAR_DIR.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(16)  # адрес картинки неугадываемый: <img> не умеет слать заголовки авторизации
        dest = AVATAR_DIR / f"{token}.jpg"
        try:
            await asyncio.to_thread(_make_avatar, data, dest)
        except Exception:
            dest.unlink(missing_ok=True)
            raise web.HTTPBadRequest(text="bad image")
        old = (await db.get_profile(user["id"]))["avatar_token"]
        await db.set_avatar_token(user["id"], token)
        if old and TOKEN_RE.match(old):
            (AVATAR_DIR / f"{old}.jpg").unlink(missing_ok=True)
        return web.json_response({"avatar": f"/avatar/{token}"})

    async def upload_background(request: web.Request):
        """Большая картинка за страницей: обрезается по центру до 900x1600. Пустое тело = вернуть стандартную."""
        user = await authed_user(request)
        data = await request.read()
        if len(data) > AVATAR_MAX:
            raise web.HTTPBadRequest(text="bad size")
        old = (await db.get_profile(user["id"]))["bg_token"]
        token = ""
        if data:
            AVATAR_DIR.mkdir(parents=True, exist_ok=True)
            token = secrets.token_urlsafe(16)
            dest = AVATAR_DIR / f"{token}.jpg"
            try:
                await asyncio.to_thread(_make_avatar, data, dest, 900, 1600, 5)
            except Exception:
                dest.unlink(missing_ok=True)
                raise web.HTTPBadRequest(text="bad image")
        await db.set_bg_token(user["id"], token)
        if old and TOKEN_RE.match(old):
            (AVATAR_DIR / f"{old}.jpg").unlink(missing_ok=True)
        return web.json_response({"bg": f"/avatar/{token}" if token else None})

    async def fav_play(request: web.Request):
        """Адрес звука песни из избранного. Первый раз песня скачивается и остаётся на диске, дальше отдаётся сразу."""
        user = await authed_user(request)
        body = await request.json()
        artist, title = str(body.get("artist", ""))[:100], str(body.get("title", ""))[:150]
        if not title or not await db.fav_has(user["id"], artist, title):
            raise web.HTTPForbidden(text="not a favorite")  # по этому адресу качаем только то, что в избранном
        try:
            token, path = await favcache.ensure(
                user["id"],
                artist,
                title,
                int(body.get("duration") or 0),
                str(body.get("cover") or ""),
                await db.fav_url(
                    user["id"], artist, title
                ),  # снова качаем ту версию, что добавили, а не подбираем новую
            )
        except Exception as e:
            logging.warning("webapp: избранное не скачалось %s - %s: %s", artist, title, str(e)[:150])
            raise web.HTTPBadGateway(text="download failed")
        return web.json_response({"url": f"/fav/{token}", "ext": path.suffix.lstrip(".")})

    async def serve_fav(request: web.Request):
        path = favcache.find(request.match_info["tok"])  # токен привязан к пользователю и треку, угадать его нельзя
        if path is None:
            raise web.HTTPNotFound()
        return web.FileResponse(
            path,
            headers={
                "Content-Type": favcache.media_type(path),
                "Cache-Control": "private, max-age=31536000, immutable",
            },
        )

    async def handoff(request: web.Request):
        """Передаёт очередь плеера в чат с ботом. Закрытая страница звук не играет, а плеер Telegram продолжает."""
        user = await authed_user(request)
        if bot is None:
            raise web.HTTPServiceUnavailable(text="no bot")
        mine = {f["key"]: f for f in await db.fav_list(user["id"])}
        batch = []
        for it in (await request.json()).get("items", [])[:10]:
            fav = mine.get(db.fav_key(str(it.get("artist", "")), str(it.get("title", ""))))
            if fav:
                batch.append(fav)
        if not batch:
            raise web.HTTPBadRequest(text="empty")
        failed = await favlib.play_favorites(bot, user["id"], user["id"], batch, progress=False, via="app")
        return web.json_response({"sent": len(batch) - failed, "failed": failed})

    async def serve_avatar(request: web.Request):
        tok = request.match_info["tok"]
        path = AVATAR_DIR / f"{tok}.jpg"
        if not TOKEN_RE.match(tok) or not path.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})

    async def favorites(request: web.Request):
        """Добавить трек в «My Favorites» или убрать оттуда. Возвращает весь список."""
        user = await authed_user(request)
        body = await request.json()
        artist, title = str(body.get("artist", ""))[:100], str(body.get("title", ""))[:150]
        if not title:
            raise web.HTTPBadRequest(text="no title")
        op = body.get("op")
        if op == "add":
            cover = str(body.get("cover") or "")
            cover = cover if cover.startswith("https://") and len(cover) < 400 else ""
            duration = int(body.get("duration") or 0)
            # в избранное попадает именно то, что человек слушал: тот же файл и та же ссылка, а не новый подбор по названию
            src, heard = _heard_version(user["id"], str(body.get("vid") or ""), artist, title, duration, body)
            await db.fav_add(user["id"], artist, title, duration, cover, (heard.origin if heard else "") or src, "app")
            file = (
                heard.path if heard else audiocache.path_for(src)
            )  # шторка и плеер держат файл 15 минут, кэш звука дольше
            if file is not None and file.exists():
                try:
                    await favcache.adopt(user["id"], artist, title, file)
                except Exception:
                    logging.exception("webapp: файл не перенесён в избранное")
            if not favcache.has(user["id"], artist, title):
                favcache.spawn(favcache.prefetch(user["id"], artist, title, duration, cover, src))
        elif op == "remove":
            await db.fav_remove(user["id"], artist, title)
        else:
            raise web.HTTPBadRequest(text="bad op")
        return web.json_response({"favorites": await db.fav_list(user["id"])})

    async def track(request: web.Request):
        """Звук любой песни из дашборда (Top tracks, Recent, песни исполнителя): по ссылке YouTube, если она
        известна, иначе поиском по названию. Песня ложится в общий кэш и в следующий раз играет сразу."""
        user = await authed_user(request)
        _purge()
        body = await request.json()
        artist, title = str(body.get("artist", ""))[:100], str(body.get("title", ""))[:150]
        if not title:
            raise web.HTTPBadRequest(text="no title")
        duration = int(body.get("duration") or 0)
        url = str(body.get("url") or "")
        # от страницы принимаем только ролик YouTube или «ленивую» ссылку на песню; остальное ищем по названию
        url = _track_source(artist, title, duration, url)
        cover = str(body.get("cover") or "")
        r = SearchResult(
            id="", title=title, artist=artist, duration=duration, url=url,
            thumb_url=cover if cover.startswith("https://") else "",
        )  # fmt: skip
        try:
            tok, d = await _get_file(user["id"], "track:" + url, r, background=bool(body.get("prefetch")))
        except Exception as e:
            logging.warning("webapp: песня не скачалась %s - %s: %s", artist, title, str(e)[:150])
            raise web.HTTPBadGateway(text="download failed")
        if tok not in played:
            played.add(tok)
            play_ids[tok] = await db.log_play(
                user["id"],
                d.title,
                d.artist,
                d.duration,
                d.source,
                url,
                "audio",
                r.thumb_url,
                auto=bool(body.get("auto")),
                via="app",
            )
        return web.json_response({"url": f"/api/file/{tok}", "play": play_ids.get(tok)})

    async def lyrics(request: web.Request):
        """Текст песни для плеера: строки с тайм-кодами, если они есть, иначе обычный текст."""
        await authed_user(request)
        body = await request.json()
        artist, title = str(body.get("artist", ""))[:100], str(body.get("title", ""))[:150]
        if not title:
            raise web.HTTPBadRequest(text="no title")
        try:
            data = await lrclib.get_lyrics(artist, title, max(int(body.get("duration") or 0), 0))
        except Exception as e:
            logging.info("webapp: текст не получен %s - %s: %s", artist, title, str(e)[:100])
            raise web.HTTPBadGateway(text="lyrics failed")  # сбой не кэшируется: в следующий раз спросим снова
        return web.json_response({"found": bool(data), **(data or {})})

    async def listened(request: web.Request):
        """Сколько секунд песни человек послушал: пропуск за секунды весит в его вкусе меньше, чем песня до конца."""
        user = await authed_user(request)
        body = await request.json()
        try:
            play, seconds = int(body.get("play")), int(float(body.get("seconds") or 0))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="bad play")
        await db.set_listened(user["id"], play, min(seconds, 24 * 3600))
        return web.json_response({"ok": True})

    async def dislike(request: web.Request):
        """«Не моё»: исполнителя месяц не предлагаем в волне и рекомендациях."""
        user = await authed_user(request)
        artist = str((await request.json()).get("artist", "")).strip()[:100]
        if not artist:
            raise web.HTTPBadRequest(text="no artist")
        await db.dislike_artist(user["id"], artist)
        _recs_cache.pop(user["id"], None)
        return web.json_response({"ok": True})

    async def artist_songs(request: web.Request):
        """Песни исполнителя для выбора в дашборде: его самые популярные треки из каталога."""
        await authed_user(request)
        name = str(request.query.get("name", "")).strip()[:100]
        if not name:
            raise web.HTTPBadRequest(text="no name")
        out = await search.search(name, 12)
        songs = out.results if out.kind == "artist" else [r for r in out.results if same_artist(name, r.artist)]
        return web.json_response(
            {
                "artist": out.artist or name,
                "items": [
                    {"title": r.title, "artist": r.artist, "duration": r.duration, "url": r.url, "cover": r.thumb_url}
                    for r in songs[:15]
                ],
            }
        )

    async def recs(request: web.Request):
        user = await authed_user(request)
        country = charts.country_for(request.headers.get("X-Timezone"), texts.current())
        items, chart = await asyncio.gather(
            _recs(user["id"], texts.current(), country), asyncio.to_thread(charts.country_chart, country)
        )
        # чарт страны показывается ниже рекомендаций на «Открытиях»
        return web.json_response({"items": items, "chart": chart[:10], "country": country})

    async def top_chart(request: web.Request):
        """Чарт, выбранный на «Открытиях»: страна (код ISO) или мировой."""
        await authed_user(request)
        country = request.query.get("country", "").strip()
        if country.lower() == charts.GLOBAL:
            country = charts.GLOBAL
        elif len(country) == 2 and country.isalpha():
            country = country.upper()
        else:
            raise web.HTTPBadRequest(text="bad country")
        items = await asyncio.to_thread(charts.country_chart, country)
        return web.json_response({"items": items[:10], "country": country})

    async def wave(request: web.Request):
        """«Моя волна»: следующая партия песен по вкусу. Страница присылает уже игравшие песни и пропущенных исполнителей."""
        user = await authed_user(request)
        body = await request.json()
        seen = {str(k)[:300] for k in body.get("seen", [])[:500]}
        skipped = {str(a).lower()[:100] for a in body.get("skipped", [])[:50]}
        n = min(max(int(body.get("n") or WAVE_BATCH), 1), WAVE_BATCH)  # первая партия мала: музыка стартует быстрее
        blocked = await db.disliked_artists(user["id"])
        skipped |= blocked
        taste = [(a, w) for a, w in await db.taste_artists(user["id"]) if a.lower() not in blocked]
        try:
            avoid = _song_index(await db.known_songs(user["id"]))
            items = []
            if (
                not taste
            ):  # новичок: сначала чарт его страны, когда он кончился (или не отвечает) — исполнители на его языке
                country = charts.country_for(request.headers.get("X-Timezone"), texts.current())
                items = await asyncio.to_thread(_chart_wave, country, seen, skipped, n, avoid)
            if len(items) < n:
                items += await asyncio.to_thread(
                    _deezer_wave, taste or _seed_taste(texts.current()), seen, skipped, n - len(items), avoid
                )
        except Exception as e:
            logging.warning("webapp: волна не собралась: %s", str(e)[:120])
            raise web.HTTPBadGateway(text="wave failed")
        return web.json_response({"items": items})

    async def health(_: web.Request):
        return web.json_response({"ok": True, "version": __version__})

    async def resolve(request: web.Request):
        """Версии трека: точное совпадение по названию и длительности — первым."""
        user = await authed_user(request)
        _purge()
        body = await request.json()
        artist, title = str(body.get("artist", ""))[:100], str(body.get("title", ""))[:150]
        want_dur = int(body.get("duration") or 0)
        if not title:
            raise web.HTTPBadRequest(text="no title")
        # fast_only: в шторке нужны скачиваемые версии этой песни, медленные источники (yt-dlp, SoundCloud) не ждём
        out = await search.search(f"{artist} {title}".strip(), 8, fast_only=True)
        want = _norm_full(title)

        def score(r: SearchResult) -> int:
            exact = _norm_full(r.title) == want and (not artist or _norm_full(artist) in _norm_full(r.artist))
            dur_ok = not want_dur or not r.duration or abs(r.duration - want_dur) <= 4
            return 0 if exact and dur_ok else 1 if exact else 2

        items = []
        for r in sorted(out.results, key=score)[:5]:
            vid = secrets.token_urlsafe(8)
            versions[vid] = (user["id"], time.time(), r)
            stok = secrets.token_urlsafe(18)  # <audio> не умеет слать заголовки, поэтому поток — по секретной ссылке
            streams[stok] = (user["id"], time.time(), vid)
            items.append(
                {
                    "vid": vid,
                    "stream": f"/api/stream/{stok}",
                    "title": r.title,
                    "artist": r.artist,
                    "duration": r.duration,
                    "cover": r.thumb_url,
                    "icon": search.ICONS.get(r.source, "🎵"),
                }
            )
        if items:
            top = versions[items[0]["vid"]][2]
            if _is_youtube(top.url):
                # YouTube играет потоком и сам попадает в кэш по ходу: заранее нужна только ссылка на звук,
                # а полная загрузка параллельно с потоком делила бы канал и качала песню дважды
                favcache.spawn(download.warm(top.url))
            else:
                favcache.spawn(_prefetch_version(user["id"], items[0]["vid"], top))
        for it in items[1:3]:  # остальным версиям заранее достаём ссылку на звук: переключение тоже будет быстрым
            favcache.spawn(download.warm(versions[it["vid"]][2].url))
        return web.json_response({"items": items})

    async def stream(request: web.Request):
        """Звук для плеера в шторке, сразу, не дожидаясь полной загрузки. Файл уже на диске — отдаём его;
        иначе YouTube проксируется через сервер (прямая ссылка привязана к IP сервера и у телефона не откроется)."""
        item = streams.get(request.match_info["tok"])
        if not item or time.time() - item[1] > STORE_TTL:
            raise web.HTTPNotFound()
        uid, _, vid = item
        entry = versions.get(vid)
        if not entry:
            raise web.HTTPNotFound()
        r = entry[2]
        now = time.time()  # песню слушают: ссылка и версия живут с последнего запроса, пауза их не губит
        streams[request.match_info["tok"]] = (uid, now, vid)
        versions[vid] = (entry[0], now, r)
        if request.match_info["tok"] not in played:
            played.add(request.match_info["tok"])
            await db.log_play(uid, r.title, r.artist, r.duration, r.source, r.url, "audio", r.thumb_url, via="app")
        tok = request.match_info["tok"]
        # файл на диске перепакован и по байтам не совпадает с потоком YouTube: начатый поток продолжаем
        # тем же источником, иначе перемотка (запрос с Range) получит куски другого файла
        if tok not in proxied:
            ready = _ready_file(uid, vid)
            path = ready[1].path if ready else audiocache.path_for(r.url)
            if path is not None:
                return web.FileResponse(
                    path, headers={"Content-Type": favcache.media_type(path), "Cache-Control": "no-store"}
                )
        if _is_youtube(r.url):
            try:
                proxied.add(tok)
                return await _proxy_youtube(request, r)
            except web.HTTPException:
                raise
            except Exception as e:
                logging.info("webapp: поток не удался %s: %s", r.url, str(e)[:120])
        # потоком нельзя (другой источник или сбой) — ждём файл целиком
        try:
            _, d = await _get_file(uid, vid, r)
        except Exception:
            raise web.HTTPBadGateway(text="download failed")
        return web.FileResponse(
            d.path, headers={"Content-Type": favcache.media_type(d.path), "Cache-Control": "no-store"}
        )

    async def _proxy_youtube(request: web.Request, r: SearchResult) -> web.StreamResponse:
        url = r.url
        for attempt in range(2):
            src = await asyncio.to_thread(download.stream_source, url)
            if src is None:
                raise RuntimeError("нет прямой ссылки")
            direct, headers, ctype = src
            asked = request.headers.get("Range")
            # без Range YouTube режет скорость; просим с начала, а клиенту отвечаем обычным 200
            headers = {**headers, "Range": asked or "bytes=0-"}
            up = await _http().get(direct, headers=headers, proxy=YT_PROXY or None)
            if up.status in (403, 410) and attempt == 0:
                logging.info("webapp: ссылка на звук не открылась (%s), извлекаем заново: %s", up.status, url)
                up.release()
                download.forget(url)  # ссылка протухла — извлекаем заново
                continue
            if up.status not in (200, 206):
                up.release()
                raise RuntimeError(f"YouTube ответил {up.status}")
            try:
                resp = web.StreamResponse(status=206 if asked and up.status == 206 else 200)
                resp.headers["Content-Type"] = ctype
                resp.headers["Accept-Ranges"] = "bytes"
                resp.headers["Cache-Control"] = "no-store"
                if "Content-Length" in up.headers:
                    resp.headers["Content-Length"] = up.headers["Content-Length"]
                if asked and "Content-Range" in up.headers:
                    resp.headers["Content-Range"] = up.headers["Content-Range"]
                await resp.prepare(request)
                # поток с начала до конца — это и есть вся песня: сохраняем её в кэш, второй раз качать не придётся
                total = int(up.headers.get("Content-Length") or 0)
                whole = (not asked or asked.strip() == "bytes=0-") and ctype == "audio/mp4" and total > 0
                tee = paths.DOWNLOAD_DIR / f"stream-{secrets.token_hex(6)}.raw.m4a" if whole else None
                if tee:
                    tee.parent.mkdir(parents=True, exist_ok=True)
                got, sink = 0, (tee.open("wb") if tee else None)
                try:
                    async for chunk in up.content.iter_chunked(64 * 1024):
                        if sink:
                            sink.write(chunk)
                        got += len(chunk)
                        await resp.write(chunk)
                except ConnectionResetError:
                    pass  # плеер сам закрыл соединение (перемотка, пауза, закрытая шторка)
                finally:
                    if sink:
                        sink.close()
                        if got == total:
                            favcache.spawn(_keep_streamed(tee, r))
                        else:
                            tee.unlink(missing_ok=True)
                return resp
            finally:
                up.release()
        raise RuntimeError("ссылка на звук не открылась")

    async def fetch(request: web.Request):
        """mode=file — скачать на сервер и отдать ссылку для плеера; mode=chat — прислать в чат с ботом."""
        user = await authed_user(request)
        body = await request.json()
        entry = versions.get(str(body.get("vid", "")))
        if not entry or entry[0] != user["id"]:
            raise web.HTTPNotFound(text="version expired")
        r, mode = entry[2], body.get("mode")
        if mode == "chat":
            if bot is None:
                raise web.HTTPServiceUnavailable(text="no bot")
            cached = await db.get_cached(f"audio:{r.url}") or await recordings.lookup(r)
            if cached and (not r.duration or not cached[3] or abs(cached[3] - r.duration) <= 15):
                file_id, title, artist, duration = cached
                try:
                    await favlib.send_audio(bot, user["id"], file_id, title=title, performer=artist, duration=duration)
                except TelegramBadRequest as exc:
                    if not favlib.invalid_file(exc):
                        raise
                    await db.invalidate_file(file_id)
                else:
                    ready = _ready_file(user["id"], str(body["vid"]))
                    if not ready or ready[0] not in played:
                        if ready:
                            played.add(ready[0])
                        await db.log_play(user["id"], title, artist, duration, "cache", r.url, "audio", via="app")
                    return web.json_response({"ok": True})
        try:
            tok, d = await _get_file(user["id"], str(body["vid"]), r)
        except Exception as e:
            logging.warning("webapp: не скачалось %s: %s", r.url, str(e)[:150])
            raise web.HTTPBadGateway(text="download failed")
        if tok not in played:  # одно прослушивание на файл, сколько бы раз его ни запросили
            played.add(tok)
            await db.log_play(user["id"], d.title, d.artist, d.duration, d.source, r.url, "audio", via="app")
        if mode == "chat":
            thumb = FSInputFile(d.thumb) if d.thumb else None
            sent = await favlib.send_audio(
                bot,
                user["id"],
                FSInputFile(d.path),
                title=d.title,
                performer=d.artist,
                duration=d.duration,
                thumbnail=thumb,
            )
            await recordings.save(r.url, sent.audio.file_id, d, r)
            return web.json_response({"ok": True})
        return web.json_response(
            {
                "url": f"/api/file/{tok}",
                "title": d.title,
                "artist": d.artist,
                "duration": d.duration,
                "ext": d.path.suffix.lstrip("."),
                "size": d.path.stat().st_size,
            }
        )

    async def serve_file(request: web.Request):
        # ссылка с секретным токеном: <audio> и загрузчик Telegram не умеют слать заголовки
        item = files.get(request.match_info["tok"])
        if not item or time.time() - item[1] > STORE_TTL or not item[3].path.exists():
            raise web.HTTPNotFound()
        d = item[3]
        # песню слушают: срок идёт с последнего запроса
        files[request.match_info["tok"]] = (item[0], time.time(), item[2], d)
        name = urllib.parse.quote(f"{d.artist} - {d.title}{d.path.suffix}".strip(" -"))
        ctype = "audio/mpeg" if d.path.suffix == ".mp3" else "audio/mp4"
        return web.FileResponse(
            d.path,
            headers={
                "Content-Type": ctype,
                "Cache-Control": "no-store",
                "Content-Disposition": f"inline; filename*=UTF-8''{name}",
            },
        )

    app = web.Application(client_max_size=AVATAR_MAX + 1024)
    app.router.add_static("/static/", INDEX.parent, show_index=False)  # картинки для страницы
    app.add_routes(
        [
            web.get("/", index),
            web.get("/admin", admin_page),
            web.get("/api/admin", admin_overview),
            web.get("/api/admin/user", admin_user),
            web.get("/healthz", health),
            web.get("/api/dashboard", dashboard),
            web.post("/api/profile", set_profile),
            web.post("/api/lang", set_lang),
            web.post("/api/avatar", upload_avatar),
            web.post("/api/background", upload_background),
            web.get("/avatar/{tok}", serve_avatar),
            web.post("/api/favorites", favorites),
            web.post("/api/favplay", fav_play),
            web.get("/fav/{tok}", serve_fav),
            web.post("/api/handoff", handoff),
            web.get("/api/recs", recs),
            web.get("/api/chart", top_chart),
            web.post("/api/wave", wave),
            web.post("/api/listened", listened),
            web.post("/api/lyrics", lyrics),
            web.post("/api/dislike", dislike),
            web.post("/api/track", track),
            web.get("/api/artist", artist_songs),
            web.post("/api/resolve", resolve),
            web.post("/api/fetch", fetch),
            web.get("/api/file/{tok}", serve_file),
            web.get("/api/stream/{tok}", stream),
        ]
    )

    async def close_client(_app: web.Application) -> None:
        if _client is not None and not _client.closed:
            await _client.close()

    app.on_cleanup.append(close_client)
    return app


async def start(bot: Bot | None, bot_token: str, bot_username: str, allowed: set[int], port: int) -> web.AppRunner:
    runner = web.AppRunner(make_app(bot, bot_token, bot_username, allowed))
    await runner.setup()
    host = os.getenv("WEBAPP_HOST", "127.0.0.1")  # дома наружу только через туннель; на хостинге 0.0.0.0
    await web.TCPSite(runner, host, port).start()
    logging.info("Мини-апп слушает http://%s:%s", host, port)
    return runner
