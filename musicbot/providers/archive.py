"""Internet Archive. Только открытые MP3 с явной отметкой CC0 или Public Domain."""

import json
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlsplit

from mutagen.mp3 import MP3

from ..net import UA, session
from ..textutil import BAD_VERSION_RE, flat, fold

if TYPE_CHECKING:
    from ..download.models import SearchResult

_ROOT = "https://archive.org"
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,159}")
_LICENSE = re.compile(r"https?://creativecommons\.org/(?:publicdomain/(?:zero|mark)/1\.0|licenses/publicdomain)/?")
_MIRROR = re.compile(r"(?:ia|dn)\d{4,8}\.[a-z]{2}\.archive\.org")
_HEADERS = {"User-Agent": UA, "Accept-Encoding": "identity"}


def _chunks(response, limit: int, deadline: float):
    if response.status_code != 200 or int(response.headers.get("Content-Length", 0)) > limit:
        raise RuntimeError(f"Internet Archive: ответ {response.status_code} или превышен лимит")
    for data in response.iter_content(64 * 1024):
        limit -= len(data)
        if limit < 0 or time.monotonic() > deadline:
            raise RuntimeError("Internet Archive: превышен лимит размера или времени")
        yield data


def _json(path: str, params=None):
    deadline = time.monotonic() + 7
    with session.get(
        _ROOT + path, params=params, headers=_HEADERS, timeout=(6, 6), stream=True, allow_redirects=False
    ) as r:
        return json.loads(b"".join(_chunks(r, 2 * 1024 * 1024, deadline)))


def _public(doc: dict) -> bool:
    return (
        doc.get("mediatype") == "audio"
        and bool(_LICENSE.fullmatch(str(doc.get("licenseurl"))))
        and not doc.get("access-restricted-item")
        and not doc.get("private")
    )


def _string(value) -> str:
    if isinstance(value, list):
        value = ", ".join(x for x in value if isinstance(x, str))
    return " ".join(value.split())[:180] if isinstance(value, str) else ""


def search(q: str, n: int = 5) -> list["SearchResult"]:
    from ..download.models import SearchResult

    # Строим фильтр только из слов, без пользовательского синтаксиса запросов.
    words = re.findall(r"[^\W_]+", fold(q[:180].lower()))
    if n < 1 or not words or len(words) > 12:
        return []
    terms = " AND ".join(f'(title:"{w}" OR creator:"{w}")' for w in words)
    params = {
        "q": 'mediatype:audio AND licenseurl:*publicdomain* AND format:("VBR MP3" OR "128Kbps MP3") AND ' + terms,
        "fl[]": ["identifier", "creator", "title", "licenseurl", "mediatype", "access-restricted-item", "private"],
        "rows": min(20, n * 3),
        "output": "json",
    }
    docs = _json("/advancedsearch.php", params).get("response", {}).get("docs", [])
    results = []
    for doc in docs:
        ident = doc.get("identifier")
        if not isinstance(ident, str) or not _ID.fullmatch(ident) or not _public(doc):
            continue
        title, artist = _string(doc.get("title")), _string(doc.get("creator"))
        if not title or (BAD_VERSION_RE.search(title) and not BAD_VERSION_RE.search(q)):
            continue
        labels = set(re.findall(r"[^\W_]+", fold(f"{title} {artist}".lower())))
        if not all(word in labels for word in words):
            continue
        results.append(SearchResult(ident, title, artist, 0, "ia://" + ident, source="ia"))
    results.sort(key=lambda hit: flat(hit.title) not in flat(q))
    return results[:n]


def _pick(item: dict, ident: str) -> tuple[dict, dict]:
    meta = item.get("metadata") or {}
    if not _public(meta) or meta.get("identifier") != ident or item.get("is_dark") or not _string(meta.get("title")):
        raise RuntimeError("Internet Archive: нет открытой лицензии или доступа")
    files = [f for f in item.get("files", []) if str(f.get("name", "")).lower().endswith(".mp3")]
    if len(files) > 1:
        files = [f for f in files if flat(_string(f.get("title"))) == flat(_string(meta["title"]))]
    if len(files) != 1:
        raise RuntimeError("Internet Archive: нельзя однозначно выбрать запись")
    f = files[0]
    # Даже единственный MP3 может быть отрывком либо другой дорожкой сборника.
    file_title = _string(f.get("title"))
    if file_title and flat(file_title) != flat(_string(meta["title"])):
        raise RuntimeError("Internet Archive: заголовок файла не совпадает с записью")
    if (
        f.get("private")
        or f.get("access-restricted-item")
        or not _LICENSE.fullmatch(str(f.get("licenseurl", meta["licenseurl"])))
    ):
        raise RuntimeError("Internet Archive: файл закрыт")
    if not re.fullmatch(r"[^/\\%?#\x00-\x1f]{1,250}", f["name"]):
        raise RuntimeError("Internet Archive: недопустимое имя файла")
    return meta, f


def _save(ident: str, name: str, dest: Path, size: int) -> None:
    suffix = f"/{ident}/{name}"
    url = _ROOT + "/download" + quote(suffix)
    deadline = time.monotonic() + 30
    for _ in range(3):
        with session.get(url, headers=_HEADERS, stream=True, allow_redirects=False, timeout=(7, 10)) as r:
            if r.is_redirect:
                url = r.headers["Location"]
                p = urlsplit(url)
                if (
                    p.scheme != "https"
                    or not _MIRROR.fullmatch(p.netloc)
                    or p.query
                    or p.fragment
                    or not re.fullmatch(r"/\d{1,3}/items" + re.escape(suffix), unquote(p.path))
                ):
                    raise RuntimeError("Internet Archive: неизвестное зеркало")
                continue
            with dest.open("wb") as stream:
                for chunk in _chunks(r, size, deadline):
                    stream.write(chunk)
            if dest.stat().st_size != size:
                raise RuntimeError("Internet Archive: файл получен не полностью")
            return
    raise RuntimeError("Internet Archive: слишком много перенаправлений")


def download(url: str, kind: str, workdir: Path) -> tuple[Path, dict]:
    from ..download.models import MAX_SIZE

    ident = url.removeprefix("ia://")
    if kind != "audio" or not url.startswith("ia://") or not _ID.fullmatch(ident):
        raise ValueError("Internet Archive: неверный адрес или формат")
    meta, f = _pick(_json("/metadata/" + ident), ident)
    size = int(f.get("size", 0))
    if not 1024 <= size <= MAX_SIZE:
        raise RuntimeError("Internet Archive: недопустимый размер файла")
    dest = workdir / "archive.mp3"
    try:
        _save(ident, f["name"], dest, size)
        duration = round(MP3(dest).info.length)
        if duration < 1:
            raise RuntimeError("Internet Archive: пустой звук")
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return dest, {
        "id": ident,
        "title": _string(meta["title"]),
        "artist": _string(f.get("artist") or meta.get("creator")),
        "duration": duration,
        "extractor_key": "Internet Archive",
    }
