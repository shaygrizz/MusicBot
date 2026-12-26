import asyncio
import base64
import html
import logging
import os
import random
import re
import shutil
import time
import urllib.parse
import uuid
from dataclasses import asdict

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

from . import (
    audio_tags,
    audiocache,
    db,
    download,
    favcache,
    favorites,
    metrics,
    paths,
    playlist_bot,
    recognize,
    recordings,
    restore,
    search,
    telegram_cache,
    texts,
    tunnel,
)
from .access import ALLOWED, allowed
from .providers import clips
from .web import app as webapp

TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_PORT = int(os.getenv("WEBAPP_PORT", "8080"))


def https_url(raw: str) -> str:
    """Telegram принимает для мини-аппа только https-ссылки: адрес без схемы («bot-1.bothost.tech») дополняем."""
    url = raw.strip().rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    return url


webapp_url = https_url(os.getenv("WEBAPP_URL", ""))  # свой https-адрес, если есть; иначе туннель

router = Router()


class LangMiddleware(BaseMiddleware):
    """На каждое обновление выставляет язык того, кто написал: все texts.say() внутри обработчика говорят на нём.
    Кто язык ещё не выбирал, получает язык интерфейса Telegram (по умолчанию английский)."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user:
            texts.use(await db.get_lang(user.id) or texts.guess(user.language_code))
        return await handler(event, data)


# Готовые треки остаются в общем кэше. Отдельные копии на десять минут не нужны.
_prefetching: dict[str, asyncio.Task] = {}
PREFETCH_TOP = 2


async def _prefetch(r: download.SearchResult) -> None:
    try:
        if not await asyncio.to_thread(audiocache.path_for, r.url):
            d = await search.fetch_audio(r.url, r)
            d.cleanup()
    except Exception as exc:
        logging.info("предзагрузка не удалась: %s", str(exc)[:120])


async def _schedule_prefetch(results: list[download.SearchResult]) -> None:
    # Search alone should never launch a batch of player requests. Only prefetch the first
    # directly playable result from another source. User selections still share in-flight work.
    if not results or len(_prefetching) >= PREFETCH_TOP:
        return
    r = results[0]
    if r.url.startswith("lazy://") or "youtube.com" in r.url or "youtu.be" in r.url:
        return
    try:
        cached = await db.cached_audio_urls([r.url])
    except Exception:
        logging.exception("не удалось проверить кэш перед предзагрузкой")
        return
    if r.url in cached or r.url in _prefetching or len(_prefetching) >= PREFETCH_TOP:
        return
    task = _prefetching[r.url] = asyncio.create_task(_prefetch(r))
    task.add_done_callback(lambda _: _prefetching.pop(r.url, None))


async def warm_recent_clip():
    """Warm at most one recently requested alternative without delaying polling."""
    if audiocache.MAX_BYTES <= 0:
        return
    try:
        for clip in clips.CATALOG:
            if await db.recently_offered(f"https://www.youtube.com/watch?v={clip.youtube_id}"):
                await _schedule_prefetch([clip.track()])
                break
    except Exception:
        logging.exception("Не удалось проверить недавние клипы")


def start_prefetch(results: list[download.SearchResult]) -> None:
    if results and audiocache.MAX_BYTES > 0:
        clip = clips.alternative(results[0], results[0].url)
        if clip:
            results = [clip.track()]
        favcache.spawn(_schedule_prefetch(results[:8]))


def fmt_dur(sec: int) -> str:
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


async def load_track(key: str) -> tuple[str, download.SearchResult | None] | None:
    entry = await db.get_button("track", key)
    if not entry:
        return None
    url, meta = entry
    return url, download.SearchResult(**meta) if meta else None


def decode_start_payload(payload: str) -> str | None:
    """Мини-апп открывает бота ссылкой /start s_<base64url(запрос)> — достаём запрос."""
    if not payload.startswith("s_"):
        return None
    raw = payload[2:]
    try:
        text = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "ignore")
    except Exception:
        return None
    return text.strip()[:100] or None


@router.message(CommandStart())
async def start(m: Message, command: CommandObject):
    if not allowed(m.from_user.id):
        return
    await db.touch_user(m.from_user.id, m.from_user.full_name)
    for clip in clips.CATALOG:
        if command.args == "clip_" + clip.youtube_id:
            start_prefetch([clip.track()])
            await m.answer(
                f"{clip.artist} — {clip.title}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[await _clip_button(clip)]]),
            )
            return
    query = decode_start_payload(command.args or "")
    if query:
        await run_search(m, query)
        return
    if await db.get_lang(m.from_user.id) is None:  # первым делом предлагаем выбрать язык
        await m.answer(texts.say("lang_choose"), reply_markup=language_keyboard("s"))
        return
    await m.answer(texts.say("start"), reply_markup=quick_keyboard())


def language_keyboard(origin: str) -> InlineKeyboardMarkup:
    """Кнопки языков с флагами. origin: «s» — выбор при /start, «g» — из настроек (там есть «Назад» и отметка выбранного)."""
    current = texts.current()
    rows = [
        [
            InlineKeyboardButton(
                text=f"{flag} {name}" + (" ✓" if origin == "g" and code == current else ""),
                callback_data=f"lang:{code}:{origin}",
            )
        ]
        for code, (flag, name) in texts.LANGS.items()
    ]
    if origin == "g":
        rows.append([InlineKeyboardButton(text=texts.say("settings_back"), callback_data="set:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_keyboard() -> InlineKeyboardMarkup:
    flag, name = texts.LANGS[texts.current()]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=texts.say("settings_lang", flag=flag, name=name), callback_data="set:lang")]
        ]
    )


@router.message(Command("settings", "language"))
async def settings_cmd(m: Message):
    if not allowed(m.from_user.id):
        return
    await m.answer(texts.say("settings_title"), parse_mode=ParseMode.HTML, reply_markup=settings_keyboard())


@router.callback_query(F.data.startswith("set:"))
async def on_settings(cb: CallbackQuery):
    if not allowed(cb.from_user.id):
        await cb.answer()
        return
    await cb.answer()
    try:
        if cb.data == "set:lang":
            await cb.message.edit_text(texts.say("lang_choose"), reply_markup=language_keyboard("g"))
        else:
            await cb.message.edit_text(
                texts.say("settings_title"), parse_mode=ParseMode.HTML, reply_markup=settings_keyboard()
            )
    except Exception:
        pass  # сообщение устарело или текст не изменился


@router.callback_query(F.data.startswith("lang:"))
async def on_language(cb: CallbackQuery, bot: Bot):
    if not allowed(cb.from_user.id):
        await cb.answer()
        return
    _, code, origin = cb.data.split(":", 2)
    if code not in texts.LANGS:
        await cb.answer()
        return
    await db.set_lang(cb.from_user.id, code)
    texts.use(code)
    await cb.answer()
    await set_menu_button(bot, cb.from_user.id)  # подпись кнопки меню тоже на новом языке
    flag, name = texts.LANGS[code]
    try:
        if origin == "s":
            await cb.message.edit_text(texts.say("lang_set", flag=flag, name=name))
        else:
            await cb.message.edit_text(
                texts.say("settings_title"), parse_mode=ParseMode.HTML, reply_markup=settings_keyboard()
            )
    except Exception:
        pass
    # кнопки под полем ввода меняются только вместе с новым сообщением
    text = texts.say("start") if origin == "s" else texts.say("lang_set", flag=flag, name=name)
    await bot.send_message(cb.message.chat.id, text, reply_markup=quick_keyboard())


@router.message(Command("app"))
async def app_cmd(m: Message):
    if not allowed(m.from_user.id):
        return
    if not webapp_url:
        await m.answer(texts.say("app_unavailable"))
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=texts.say("app_button"), web_app=WebAppInfo(url=webapp_url)),
            ]
        ]
    )
    await m.answer(texts.say("app_text"), reply_markup=kb)


@router.message(Command("help"))
async def help_cmd(m: Message):
    await m.answer(texts.say("help"), reply_markup=quick_keyboard())


@router.message(Command("stats"))
async def stats(m: Message):
    s = await db.user_stats(m.from_user.id)
    if not s["total"]:
        await m.answer(texts.say("stats_empty"))
        return
    hours = s["seconds"] / 3600
    lines = [texts.say("stats_title"), texts.say("stats_tracks", n=s["total"]), texts.say("stats_time", hours=hours)]
    if s["top_artists"]:
        lines.append(texts.say("stats_top_artists"))
        lines += [f"{i}. {html.escape(a)} ({c})" for i, (a, c) in enumerate(s["top_artists"], 1)]
    if s["top_tracks"]:
        lines.append(texts.say("stats_top_tracks"))
        lines += [
            f"{i}. {html.escape(t)}, {html.escape(a or texts.say('unknown'))} ({c})"
            for i, (t, a, c) in enumerate(s["top_tracks"], 1)
        ]
    await m.answer("\n".join(lines), parse_mode=ParseMode.HTML)


@router.message(Command("admin"))
async def admin(m: Message):
    """Скрытая команда (нет в меню): открывает админку тому, чей ID указан в ADMIN_USERS."""
    if not webapp.ADMINS:
        await m.answer(f"Admin is not set up. Add ADMIN_USERS={m.from_user.id} to .env and restart the bot.")
        return
    if m.from_user.id not in webapp.ADMINS:
        return  # остальным молчим
    if not webapp_url:
        await m.answer("The dashboard address is not ready yet. Try again in a minute.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Open admin", web_app=WebAppInfo(url=f"{webapp_url}/admin"))]]
    )
    await m.answer("Admin panel.", reply_markup=kb)


@router.message(F.document, F.caption.startswith("/restore"))
async def restore_cmd(m: Message, bot: Bot):
    """Скрытая команда администратора для переезда: файл musicbot.db или avatars.zip с подписью /restore."""
    if m.from_user.id not in webapp.ADMINS:
        return  # остальным молчим
    doc = m.document
    name = (doc.file_name or "").lower()
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await m.answer("The file is larger than 20 MB: Telegram does not let bots download it.")
        return
    if not name.endswith((".db", ".zip")):
        await m.answer("Send musicbot.db or avatars.zip with the caption /restore.")
        return
    workdir = paths.DOWNLOAD_DIR / f"restore-{uuid.uuid4().hex[:8]}"
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        src = workdir / ("incoming.db" if name.endswith(".db") else "incoming.zip")
        await bot.download(doc, destination=src)
        if name.endswith(".db"):
            counts, backup = await restore.replace_database(src)
            summary = ", ".join(f"{t}: {n}" for t, n in counts.items())
            kept = f"\nPrevious database saved as {backup.name}." if backup else ""
            await m.answer(f"Database restored ({summary}).\nStored at {db.DB_PATH}.{kept}")
        else:
            n = await asyncio.to_thread(restore.restore_avatars, src, webapp.AVATAR_DIR)
            await m.answer(f"Profile pictures restored: {n}.\nStored in {webapp.AVATAR_DIR}.")
    except Exception as e:
        logging.exception("restore failed")
        await m.answer(f"Restore failed: {e}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


FAV_BATCH = 10  # столько песен отправляем за одно нажатие «Play all»
FAV_SHOWN = 10  # столько песен показываем в списке (остальные доступны через «Play all»)
playing_favs: set[int] = set()  # у кого уже идёт отправка плейлиста


def quick_keyboard() -> ReplyKeyboardMarkup:
    """Постоянные кнопки под полем ввода: плейлист «любимого» и дашборд всегда под рукой."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=texts.say("kb_favorites")), KeyboardButton(text=texts.say("kb_dashboard"))]],
        resize_keyboard=True,
        is_persistent=True,
    )


def favorites_keyboard(favs: list[dict]) -> InlineKeyboardMarkup:
    # «Play all» и «Shuffle» — каждая в своём ряду на всю ширину; названия песен выводит текст сообщения
    # (favorites_text), а под ним компактные кнопки с номерами: в подпись кнопки длинное название не помещается.
    # Кнопки воспроизведения открывают плеер дашборда: он сам запускает очередь (бот не умеет «включить музыку»
    # в приложении Telegram). Без адреса дашборда остаётся отправка файлов в чат.
    def play_button(text: str, query: str, fallback: str) -> InlineKeyboardButton:
        if webapp_url:
            return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=f"{webapp_url}/?{query}"))
        return InlineKeyboardButton(text=text, callback_data=fallback)

    rows = [
        [play_button(texts.say("fav_play_all"), "play=favorites", "favplay:all:0")],
        [play_button(texts.say("fav_shuffle"), "play=shuffle", "favplay:shuf:0")],
    ]
    numbers = [
        play_button(f"▶ {i}", f"play=favorites&i={i}", f"favplay:one:{f['id']}")
        for i, f in enumerate(favs[:FAV_SHOWN], 1)
    ]
    rows += [numbers[k : k + 5] for k in range(0, len(numbers), 5)]
    rows.append([InlineKeyboardButton(text=texts.say("fav_send"), callback_data="favplay:all:0")])  # файлы в чат
    return InlineKeyboardMarkup(inline_keyboard=rows)


def favorites_text(favs: list[dict]) -> str:
    """Список песен текстом: названия видны целиком, длинные переносятся на новую строку."""
    lines = [texts.say("fav_title", n=len(favs)), ""]
    for i, f in enumerate(favs[:FAV_SHOWN], 1):
        name = html.escape(f["title"])
        who = html.escape(f["artist"])
        lines.append(f"{i}. {who} - {name}" if who else f"{i}. {name}")
    if len(favs) > FAV_SHOWN:
        lines.append("\n" + texts.say("fav_rest", n=len(favs) - FAV_SHOWN))
    return "\n".join(lines)


@router.message(Command("favorites"))
@router.message(F.text.in_(texts.variants("kb_favorites")))
async def favorites_cmd(m: Message):
    if not allowed(m.from_user.id):
        return
    favs = await db.fav_list(m.from_user.id)
    if not favs:
        await m.answer(texts.say("fav_empty"))
        return
    await m.answer(favorites_text(favs), parse_mode=ParseMode.HTML, reply_markup=favorites_keyboard(favs))


@router.message(F.text.in_(texts.variants("kb_dashboard")))
async def dashboard_button(m: Message):
    await app_cmd(m)


@router.callback_query(F.data.startswith("favplay:"))
async def on_favplay(cb: CallbackQuery, bot: Bot):
    if not allowed(cb.from_user.id):
        await cb.answer()
        return
    uid = cb.from_user.id
    _, mode, arg = cb.data.split(":", 2)
    favs = await db.fav_list(uid)
    if not favs:
        await cb.answer(texts.say("fav_empty"), show_alert=True)
        return
    next_offset = None
    if mode == "one":
        batch = [f for f in favs if str(f["id"]) == arg][:1]
    elif mode == "shuf":
        batch = random.sample(favs, min(FAV_BATCH, len(favs)))
    else:
        try:
            offset = max(0, int(arg))
        except ValueError:
            offset = 0
        batch = favs[offset : offset + FAV_BATCH]
        if offset + FAV_BATCH < len(favs):
            next_offset = offset + FAV_BATCH
    if not batch:
        await cb.answer()
        return
    if uid in playing_favs:
        await cb.answer(texts.say("fav_busy"), show_alert=True)
        return
    await cb.answer()
    playing_favs.add(uid)
    try:
        await favorites.play_favorites(bot, cb.message.chat.id, uid, batch)
    finally:
        playing_favs.discard(uid)
    if next_offset is not None:
        n = min(FAV_BATCH, len(favs) - next_offset)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=texts.say("fav_next", n=n), callback_data=f"favplay:all:{next_offset}")]
            ]
        )
        await cb.message.answer(texts.say("fav_more", n=len(favs) - next_offset), reply_markup=kb)


async def show_match(status, rec: recognize.Recognized, extra_rows=None):
    """Доступ к аудио сразу. Источник подбирается стандартным загрузчиком, версии — по кнопке."""
    track = download.SearchResult(
        id="recognized",
        title=rec.title,
        artist=rec.artist,
        duration=0,
        url=search.lazy_for(rec.artist, rec.title),
        thumb_url=rec.cover,
        source="top",
    )
    deep = await db.save_button("deep", f"{rec.artist} {rec.title}".strip())
    all_key = await remember_all(rec.artist, rec.title, deep, extra_rows)
    await status.edit_text(
        texts.say("match_audio", song=html.escape(f"{rec.artist} — {rec.title}" if rec.artist else rec.title)),
        parse_mode=ParseMode.HTML,
        reply_markup=await results_keyboard([track], deep, all_key=all_key, extra_rows=extra_rows),
    )
    start_prefetch([track])


@router.message(
    F.voice
    | F.audio
    | F.video
    | F.video_note
    | F.document.mime_type.startswith("audio/")
    | F.document.file_name.lower().endswith((".ogg", ".opus", ".flac", ".mp3", ".wav", ".m4a", ".aac"))
)
async def on_media(m: Message, bot: Bot):
    if not allowed(m.from_user.id):
        return
    await db.touch_user(m.from_user.id, m.from_user.full_name)
    media = m.voice or m.audio or m.video or m.video_note or m.document
    oversized = media.file_size and media.file_size > 20 * 1024 * 1024
    if oversized:
        if hint := audio_tags.hint(media, None):
            await run_search(m, " ".join(hint).strip(), from_tags=True)
        else:
            await m.answer(texts.say("input_too_big"))
        return
    status = await m.answer(texts.say("recognizing"))
    workdir = paths.DOWNLOAD_DIR / f"in_{uuid.uuid4().hex[:8]}"
    workdir.mkdir(parents=True, exist_ok=True)
    src = workdir / "input"
    rec = None
    failed = False
    started = time.monotonic()
    try:
        try:
            await bot.download(media, destination=src)
            rec = await recognize.recognize(src)
        except Exception:
            failed = True
            logging.exception("recognition failed")
        if not rec:
            hint = await asyncio.to_thread(audio_tags.hint, media, src)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    metrics.record("Recognition", started, "ok" if rec else "Error" if failed else "No match")
    if rec:
        await show_match(status, rec)
    elif hint:
        await run_search(m, " ".join(hint).strip(), status, from_tags=True)
    else:
        await status.edit_text(texts.say("recognize_error" if failed else "not_recognized"))


@router.message(F.text)
async def on_text(m: Message):
    if not allowed(m.from_user.id):
        return
    await db.touch_user(m.from_user.id, m.from_user.full_name)
    text = m.text.strip()
    url = download.extract_url(text)
    if url:
        if is_music_video(url):
            await run_link_music(m, url)
            return
        kb = await link_keyboard(url)
        whole = await playlist_bot.whole_playlist_button(url)  # песня из плейлиста: можно взять и весь список
        if whole:
            kb.inline_keyboard.append([whole])
        await m.answer(texts.say("ask_link"), reply_markup=kb)
        return

    await run_search(m, text)


def is_music_video(url: str) -> bool:
    """Ролики, где главное, как правило, музыка за кадром: сначала узнаём её, потом предлагаем скачать."""
    host = urllib.parse.urlparse(url).netloc.lower()
    return any(h in host for h in ("tiktok.com", "tt.site", "instagram.com"))


async def link_keyboard(url: str) -> InlineKeyboardMarkup:
    """Скачать ссылку как есть: звук из ролика или само видео."""
    return InlineKeyboardMarkup(inline_keyboard=await link_buttons(url, find_song=True))


async def link_buttons(
    url: str, audio_label: str | None = None, find_song: bool = False
) -> list[list[InlineKeyboardButton]]:
    key = await db.save_button("track", [url, None])
    rows = [
        [
            InlineKeyboardButton(text=audio_label or texts.say("btn_audio"), callback_data=f"dl:a:{key}"),
            InlineKeyboardButton(text=texts.say("btn_video"), callback_data=f"dl:v:{key}"),
        ]
    ]
    if find_song:
        rows.append([InlineKeyboardButton(text=texts.say("btn_find_song"), callback_data=f"fs:{key}")])
    return rows


def video_song(title: str, uploader: str) -> tuple[str, str]:
    """Название ролика вроде «Artist - Song (Official Video)» -> (исполнитель, песня)."""
    t = re.sub(r"[(\[].*?[)\]]", " ", title).strip()
    parts = re.split(r"\s[-–—]\s", t, maxsplit=1)  # в названиях бывают и дефис, и короткое, и длинное тире
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return uploader, t


async def full_versions(artist: str, title: str):
    """Все версии песни: больше запросов и видов, длинный список."""
    return await search.versions(artist, title, limit=40, per_kind=3, full=True)


async def remember_all(artist: str, title: str, deep_key: str | None, extra_rows: list | None) -> str:
    rows = [[btn.model_dump(exclude_none=True) for btn in row] for row in extra_rows or []]
    return await db.save_button("allv", [artist, title, deep_key, rows])


@router.callback_query(F.data == "noop")
async def on_noop(cb: CallbackQuery):
    await cb.answer()


@router.callback_query(F.data.startswith("allv:"))
async def on_all_versions(cb: CallbackQuery):
    """Под быстрым списком версий: ищем все варианты песни и заменяем кнопки в том же сообщении."""
    if not allowed(cb.from_user.id):
        await cb.answer()
        return
    entry = await db.get_button("allv", cb.data.split(":", 1)[1])
    if not entry:
        await cb.answer(texts.say("expired"), show_alert=True)
        return
    artist, title, deep_key, saved_rows = entry
    extra_rows = [[InlineKeyboardButton(**btn) for btn in row] for row in saved_rows]
    await cb.answer()
    saved = None
    try:
        saved = cb.message.reply_markup
        busy = InlineKeyboardButton(text=texts.say("searching_versions"), callback_data="noop")  # от двойного нажатия
        rows = [
            [busy] if row[0].callback_data and row[0].callback_data.startswith("allv:") else row
            for row in saved.inline_keyboard
        ]
        await cb.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        outcome = await full_versions(artist, title)
        if not outcome.results:
            raise LookupError("no versions")
        await cb.message.edit_reply_markup(
            reply_markup=await results_keyboard(outcome.results, deep_key, extra_rows=extra_rows)
        )
    except Exception:
        logging.exception("all versions failed")
        try:
            await cb.message.edit_reply_markup(reply_markup=saved)
        except Exception:
            pass
        return
    start_prefetch(outcome.results)


@router.callback_query(F.data.startswith("fs:"))
async def on_find_song(cb: CallbackQuery):
    """Ссылка на видео: определяем песню в ролике и показываем все её версии (slowed, reverb, полные, неполные…)."""
    if not allowed(cb.from_user.id):
        await cb.answer()
        return
    entry = await load_track(cb.data.split(":", 1)[1])
    if not entry:
        await cb.answer(texts.say("expired"), show_alert=True)
        return
    url = entry[0]
    await cb.answer()
    status = await cb.message.answer(texts.say("recognizing"))
    artist = title = ""
    guessed = False
    try:
        d = await download.download(url, "audio", None)
        try:
            rec = await recognize.recognize(d.path)
            guessed = not rec
            artist, title = (rec.artist, rec.title) if rec else video_song(d.title, d.artist)  # не узнали — по названию
        finally:
            d.cleanup()
    except Exception:
        logging.exception("find song: recognition failed")
    if not title:
        await status.edit_text(texts.say("not_recognized"))
        return
    fields = {"artist": html.escape(artist), "title": html.escape(title)}
    await status.edit_text(texts.say("searching_versions"))
    try:
        outcome = await full_versions(artist, title)
    except Exception:
        logging.exception("versions search failed")
        await status.edit_text(texts.say("search_error"))
        return
    if not outcome.results:
        await status.edit_text(texts.say("versions_none", **fields), parse_mode=ParseMode.HTML)
        return
    await status.edit_text(
        texts.say("versions_found" if guessed else "recognized", **fields),
        parse_mode=ParseMode.HTML,
        reply_markup=await results_keyboard(outcome.results),
    )
    start_prefetch(outcome.results)


async def run_link_music(m: Message, url: str):
    """TikTok/Instagram: определяем музыку из ролика и показываем её версии. Кнопки скачать звук ролика
    или само видео остаются под списком."""
    status = await m.answer(texts.say("recognizing"))
    rec = None
    try:
        d = await download.download(url, "audio", None)  # звук ролика (у TikTok это «оригинальный звук»)
        try:
            rec = await recognize.recognize(d.path)
        finally:
            d.cleanup()
    except Exception:
        logging.exception("link recognition failed")
    raw = await link_buttons(url, texts.say("btn_original_sound"))
    if not rec:
        await status.edit_text(texts.say("link_not_recognized"), reply_markup=InlineKeyboardMarkup(inline_keyboard=raw))
        return
    await show_match(status, rec, raw)


async def run_search(m: Message, text: str, wait=None, *, from_tags=False):
    wait = wait or await m.answer(texts.say("searching"))
    started = time.monotonic()
    try:
        outcome = await recordings.quick(text) or await search.search(text)
        if not outcome.results:
            await wait.edit_text(texts.say("deep_searching"))
            outcome = await search.search(text, deep=True)
    except Exception as exc:
        metrics.record("Search", started, metrics.reason(exc), "" if from_tags else text)
        logging.exception("search failed")
        await wait.edit_text(texts.say("search_error"))
        return
    results = outcome.results
    clip = clips.for_query(text)
    if clip and not any(clips.alternative(r, r.url) == clip or r.url == clip.page for r in results):
        results = [clip.track(), *results]
    metrics.record("Search", started, "ok" if results else "Empty", "" if from_tags else text)
    deep_key = await db.save_button("deep", outcome.query or text)
    if not results:
        deep_kb = await results_keyboard([], deep_key)
        if outcome.hint:
            await wait.edit_text(texts.say("catalog_hint", hint=outcome.hint), reply_markup=deep_kb)
        else:
            await wait.edit_text(texts.say("nothing_deep"), reply_markup=deep_kb)
        return
    is_artist = outcome.kind == "artist"
    header, parse_mode = (texts.say("artist_found", artist=outcome.artist) if is_artist else texts.say("found")), None
    all_key = None
    if not is_artist and (results[0].verified or results[0].exact):
        first = results[0]
        all_key = await remember_all(first.artist, first.title, deep_key, None)
    if from_tags:
        header = texts.say("tag_guess", query=text)
    start_prefetch(results)
    await wait.edit_text(
        header,
        parse_mode=parse_mode,
        reply_markup=await results_keyboard(results, deep_key, more=is_artist, all_key=all_key),
    )


async def _clip_button(clip: clips.Clip):
    track = clip.track()
    key = await db.save_button("track", [track.url, asdict(track)])
    return InlineKeyboardButton(text=texts.say("clip_audio", time=fmt_dur(track.duration)), callback_data=f"dl:a:{key}")


async def results_keyboard(
    results: list[download.SearchResult],
    deep_key: str | None = None,
    more: bool = False,
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
    all_key: str | None = None,
) -> InlineKeyboardMarkup:
    rows = []
    keys = await db.save_buttons("track", [[r.url, asdict(r)] for r in results]) if results else []
    offered = {r.url for r in results}
    for r, key in zip(results, keys):
        who = f"{r.artist[:20]} — " if r.artist else ""
        tag = f"{r.label}: " if r.label and r.label != "Original" else ""
        label = f"{search.ICONS.get(r.source, '🎵')} {tag}{who}{r.title}"[:50]
        if r.duration:
            label += f" · {fmt_dur(r.duration)}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"dl:a:{key}")])
        clip = clips.alternative(r, r.url)
        if clip and clip.page not in offered:
            offered.add(clip.page)
            rows.append([await _clip_button(clip)])
    if all_key:
        rows.append([InlineKeyboardButton(text=texts.say("btn_all_versions"), callback_data=f"allv:{all_key}")])
    if deep_key:
        label = texts.say("more_button" if more else "deep_button")
        rows.append([InlineKeyboardButton(text=label, callback_data=f"deep:{deep_key}")])
    rows.extend(extra_rows or [])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("deep:"))
async def on_deep(cb: CallbackQuery):
    if not allowed(cb.from_user.id):
        await cb.answer()
        return
    query = await db.get_button("deep", cb.data.split(":", 1)[1])
    if not query:
        await cb.answer(texts.say("expired"), show_alert=True)
        return
    await cb.answer()
    await cb.message.edit_text(texts.say("deep_searching"))
    started = time.monotonic()
    try:
        outcome = await search.search(query, deep=True)
        metrics.record("Deep search", started, "ok" if outcome.results else "Empty")
    except Exception as exc:
        metrics.record("Deep search", started, metrics.reason(exc))
        logging.exception("deep search failed")
        await cb.message.edit_text(texts.say("search_error"))
        return
    if not outcome.results:
        await cb.message.edit_text(texts.say("deep_nothing"))
        return
    await cb.message.edit_text(texts.say("deep_found"), reply_markup=await results_keyboard(outcome.results))
    start_prefetch(outcome.results)


fav_keyboard = favorites.fav_keyboard  # кнопка «в избранное» под присланной песней


@router.callback_query(F.data.startswith("fav:"))
async def on_favorite(cb: CallbackQuery):
    if not allowed(cb.from_user.id):
        await cb.answer()
        return
    try:
        play_id = int(cb.data.split(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    play = await db.get_play(play_id)
    if not play or play["user_id"] != cb.from_user.id:
        await cb.answer(texts.say("expired"), show_alert=True)
        return
    uid = cb.from_user.id
    if await db.fav_has(uid, play["artist"], play["title"]):
        await db.fav_remove(uid, play["artist"], play["title"])
        now_fav, note = False, texts.say("fav_removed")
    else:
        src = (
            play["url"] if play["kind"] == "audio" else ""
        )  # ссылка, по которой песню скачали: качаем снова ту же версию
        await db.fav_add(uid, play["artist"], play["title"], play["duration"], play["cover"], src, "bot")
        # заранее сохраняем звук на диск: дальше песня будет играть мгновенно и больше не скачивается заново
        favcache.spawn(favcache.prefetch(uid, play["artist"], play["title"], play["duration"], play["cover"], src))
        now_fav, note = True, texts.say("fav_added")
    await cb.answer(note)
    try:
        await cb.message.edit_reply_markup(reply_markup=fav_keyboard(play_id, now_fav))
    except Exception:
        pass  # сообщение могло быть удалено или кнопка не изменилась


# First upload publishes the Telegram file ID before concurrent callers check the cache.
_uploads: dict[str, asyncio.Event] = {}


@router.callback_query(F.data.startswith("dl:"))
async def on_download(cb: CallbackQuery, bot: Bot):
    if not allowed(cb.from_user.id):
        await cb.answer()
        return
    _, k, key = cb.data.split(":", 2)
    entry = await load_track(key)
    if not entry:
        await cb.answer(texts.say("expired"), show_alert=True)
        return
    url, meta = entry
    kind = "audio" if k == "a" else "video"
    if kind == "audio":
        url = download.audio_url(url)
    await cb.answer(texts.say("downloading_short"))
    start = time.monotonic()
    if kind == "audio":
        pending = _uploads.get(url)
        if pending:
            await pending.wait()
        else:
            ready = _uploads[url] = asyncio.Event()
            try:
                return await _deliver_button(cb, bot, url, meta, kind, start)
            finally:
                _uploads.pop(url, None)
                ready.set()
    await _deliver_button(cb, bot, url, meta, kind, start)


async def _deliver_button(cb, bot, url, meta, kind, start):
    status = None
    phase = "Lookup"
    cache_key = f"{kind}:{url}"
    uid, chat = cb.from_user.id, cb.message.chat.id
    cover = meta.thumb_url if meta else ""
    try:
        cached = await db.get_cached(cache_key)
        if cached and meta and meta.duration and cached[3] and abs(cached[3] - meta.duration) > 15:
            cached = None
        if kind == "audio":
            cached = cached or await recordings.lookup(meta)
            d = None
            if not cached:
                # Короткая загрузка с диска не требует двух лишних запросов к Telegram.
                phase = "Download"
                task = asyncio.create_task(search.fetch_audio(url, meta))
                try:
                    done, _ = await asyncio.wait([task], timeout=0.7)
                    if not done:
                        try:
                            status = await cb.message.answer(texts.say("downloading"))
                        except Exception:
                            logging.info("не удалось отправить индикатор загрузки")
                    d = await task
                    metrics.record("Download", start)
                except asyncio.CancelledError:
                    task.add_done_callback(_cleanup_cancelled)
                    raise
            phase = "Telegram"
            await favorites.deliver_favorite(
                bot,
                chat,
                uid,
                {
                    "lazy": url,
                    "cover": cover,
                    "cached": cached,
                    "d": d,
                    "meta": meta,
                },
            )
        else:
            if not cached:
                status = await cb.message.answer(texts.say("downloading"))
            await _deliver_video(bot, chat, uid, url, meta, cached)
        if kind == "audio":
            metrics.record("Delivery", start)
            if cached:
                metrics.record("Telegram cache", start)
        logging.info("отправка %s: %.2f с, file_id в кэше: %s", kind, time.monotonic() - start, bool(cached))
    except Exception as e:
        if kind == "audio":
            metrics.record("Delivery", start, phase + " · " + metrics.reason(e))
            if phase == "Download":
                metrics.record("Download", start, metrics.reason(e))
        logging.exception("download failed")
        message = texts.say("too_big" if "50 MB" in str(e) else "dl_fail")
        keyboard = None
        if phase == "Download" and "50 MB" not in str(e):
            if clip := clips.alternative(meta, url):
                message = texts.say("clip_available")
                keyboard = InlineKeyboardMarkup(inline_keyboard=[[await _clip_button(clip)]])
            elif url in clips.PAGES:
                message = texts.say("clip_failed")
                keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text=texts.say("clip_open"), url=url)]]
                )
            elif metrics.reason(e) == "YouTube unavailable" or (
                download.youtube_block_left()
                and ("youtube.com" in url or "youtu.be" in url or url.startswith("lazy://"))
            ):
                message = texts.say("dl_source_unavailable")
                if webapp.YT_WATCH_RE.fullmatch(url):
                    keyboard = InlineKeyboardMarkup(
                        inline_keyboard=[[InlineKeyboardButton(text=texts.say("yt_open"), url=url)]]
                    )
        if status:
            await status.edit_text(message, reply_markup=keyboard)
        else:
            await cb.message.answer(message, reply_markup=keyboard)
        return
    if status:
        try:
            await status.delete()
        except Exception:
            logging.info("не удалось удалить индикатор загрузки")


def _cleanup_cancelled(task):
    if not task.cancelled() and task.exception() is None:
        task.result().cleanup()


async def _deliver_video(bot, chat, uid, url, meta, cached):
    cover = meta.thumb_url if meta else ""
    if cached:
        file_id, title, artist, duration = cached
        try:
            await bot.send_video(chat, file_id, duration=duration)
        except TelegramBadRequest as exc:
            if not favorites.invalid_file(exc):
                raise
            await db.invalidate_file(file_id)
        else:
            await db.log_play(uid, title, artist, duration, "cache", url, "video", cover, via="bot")
            return
    d = await download.download(url, "video", meta)
    try:
        sent = await bot.send_video(
            chat,
            FSInputFile(d.path),
            caption=d.title[:200],
            duration=d.duration,
            thumbnail=FSInputFile(d.thumb) if d.thumb else None,
            supports_streaming=True,
        )
        await db.log_play(uid, d.title, d.artist, d.duration, d.source, url, "video", cover, via="bot")
        await db.set_cached(f"video:{url}", sent.video.file_id, d.title, d.artist, d.duration)
    finally:
        d.cleanup()


async def set_menu_button(bot: Bot, chat_id: int | None = None) -> None:
    """Кнопка меню с дашбордом; для chat_id — личная, с подписью на языке пользователя."""
    if not webapp_url:
        return
    try:
        await bot.set_chat_menu_button(
            chat_id=chat_id,
            menu_button=MenuButtonWebApp(text=texts.say("menu_button"), web_app=WebAppInfo(url=webapp_url)),
        )
    except Exception:
        logging.exception("не удалось установить кнопку меню")


async def setup_webapp(bot: Bot, bot_username: str):
    """Поднимает локальный сервер дашборда, туннель (если нет своего адреса) и кнопку меню."""
    global webapp_url
    runner = await webapp.start(bot, TOKEN, bot_username, ALLOWED, WEBAPP_PORT)
    tun = None
    if not webapp_url:
        tun = await tunnel.start(WEBAPP_PORT)
        if tun:
            webapp_url = tun[1]
    if not webapp_url:
        logging.warning("Дашборд работает только локально: нет cloudflared и WEBAPP_URL")
        return runner, None
    await set_menu_button(bot)
    logging.info("Дашборд: %s", webapp_url)
    return runner, (tun[0] if tun else None)


async def main():
    logging.basicConfig(level=logging.INFO)
    download.init()
    if not TOKEN:
        raise SystemExit("Нет BOT_TOKEN в .env")
    await db.init_db()
    warm_task = asyncio.create_task(search.keep_warm())  # noqa: F841 — прогрев: поиск идёт по готовым соединениям
    bot = Bot(TOKEN)
    telegram_cache.configure(bot)
    dp = Dispatcher()
    dp.update.outer_middleware(LangMiddleware())
    dp.include_router(playlist_bot.router)  # раньше общего: ссылки на плейлисты и пересланные песни
    dp.include_router(router)
    me = await bot.get_me()
    logging.info("Бот запущен: @%s", me.username)
    try:
        for code in texts.LANGS:  # английский — для всех остальных; ru и it — тем, у кого Telegram на этом языке
            scope = None if code == texts.DEFAULT else code
            await bot.set_my_commands(
                [
                    BotCommand(command=cmd, description=texts.say(key, code))
                    for cmd, key in [
                        ("favorites", "cmd_favorites"),
                        ("app", "cmd_app"),
                        ("stats", "cmd_stats"),
                        ("settings", "cmd_settings"),
                        ("help", "cmd_help"),
                        ("start", "cmd_start"),
                    ]
                ],
                language_code=scope,
            )
            await bot.set_my_description(texts.say("bot_description", code), language_code=scope)
            await bot.set_my_short_description(texts.say("bot_short", code), language_code=scope)
    except Exception:
        logging.exception("не удалось обновить описание бота")
    runner, tunnel_proc = await setup_webapp(bot, me.username)
    favcache.spawn(warm_recent_clip())
    try:
        await dp.start_polling(bot)
    finally:
        if tunnel_proc and tunnel_proc.returncode is None:
            tunnel_proc.terminate()
        await runner.cleanup()  # закрывает и общий ClientSession мини-аппа (on_cleanup)
