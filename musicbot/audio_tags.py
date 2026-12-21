"""Подсказка для поиска по тегам. Имя файла и теги не подтверждают личность трека."""

import re
from pathlib import Path

import mutagen


def _clean(value: str | None) -> str:
    return " ".join((value or "").split())[:160]


def hint(media, src: Path | None) -> tuple[str, str] | None:
    artist = _clean(getattr(media, "performer", None))
    title = _clean(getattr(media, "title", None))
    if src and not (artist and title):
        try:
            tags = mutagen.File(src, easy=True)
            if tags:
                artist = artist or _clean(tags.get("artist", [""])[0])
                title = title or _clean(tags.get("title", [""])[0])
        except (OSError, mutagen.MutagenError, TypeError, ValueError, IndexError, AttributeError):
            pass
    if not artist or not title:
        stem = Path(getattr(media, "file_name", None) or "").stem.replace("_", " ")
        pair = re.split(r"\s+[-–—]\s+", stem, maxsplit=1)
        if len(pair) == 2:
            artist = artist or _clean(pair[0])
            title = title or _clean(pair[1])
    if not title or re.fullmatch(
        r"(?:audio|voice|track|unknown|recording|untitled|аудио|запись)[\s_-]*\d*", title, re.I
    ):
        return None
    return artist, title
