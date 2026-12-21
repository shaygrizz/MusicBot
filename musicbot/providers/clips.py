"""Checked music videos, explicitly separate from the album recording."""

import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from .. import net
from ..textutil import flat


@dataclass(frozen=True)
class Clip:
    artist: str
    title: str
    seconds: int
    page: str
    youtube_id: str

    def track(self):
        from ..download.models import SearchResult

        return SearchResult(
            self.youtube_id, f"{self.title} (Music Video)", self.artist, self.seconds, self.page, source="clip"
        )


# Verified by recording fingerprint. Only editorially checked pages can reach the player.
CATALOG = (
    Clip(
        "Silly",
        "Ich sag nicht ja",
        267,
        "https://www.universal-music.de/silly/videos/ich-sag-nicht-ja-silly-226310",
        "d5t9KOaHKPw",
    ),
)
PAGES = {c.page: c for c in CATALOG}
_HOST = "https://hls.universal-music.de"
_pool = ThreadPoolExecutor(5, thread_name_prefix="clip")


def for_query(query):
    return next((c for c in CATALOG if flat(query) == flat(c.artist + c.title)), None)


def alternative(meta, url=""):
    for c in CATALOG:
        if url == c.page:
            return None
        if url == f"https://www.youtube.com/watch?v={c.youtube_id}":
            return c
        if meta and flat(meta.artist) == flat(c.artist) and flat(meta.title) == flat(c.title):
            return c
    return None


def _read(url, deadline, limit=65536, redirect=False):
    if not url.startswith(_HOST + "/") or time.monotonic() >= deadline:
        raise RuntimeError("Clip: invalid host or timeout")
    with net.session.get(url, timeout=(5, 7), stream=True, allow_redirects=False) as response:
        if redirect and response.status_code in (301, 302, 307, 308):
            dest = urljoin(url, response.headers["Location"])
            return dest, None
        if response.status_code != 200:
            raise RuntimeError(f"Clip: HTTP {response.status_code}")
        data = bytearray()
        for chunk in response.iter_content(65536):
            if time.monotonic() >= deadline or len(data) + len(chunk) > limit:
                raise RuntimeError("Clip: size or time limit")
            data.extend(chunk)
        return url, data


def _parts(clip, deadline):
    vid = clip.page.rsplit("-", 1)[1]
    root, master = _read(f"{_HOST}/get?id={vid}", deadline, redirect=True)
    if master is None:
        root, master = _read(root, deadline)
    audio = re.search(r'^#EXT-X-MEDIA:TYPE=AUDIO,[^\n]*?URI="([^"]+)"', master.decode(), re.M)
    if not audio or b"EXT-X-SESSION-KEY" in master:
        raise RuntimeError("Clip: no clear audio")
    playlist, raw = _read(urljoin(root, audio[1]), deadline)
    lines = raw.decode().strip().splitlines()
    if not lines or lines[0] != "#EXTM3U" or lines[-1] != "#EXT-X-ENDLIST" or b"EXT-X-KEY" in raw:
        raise RuntimeError("Clip: unsupported playlist")
    segments = [urljoin(playlist, line) for line in lines if line and not line.startswith("#")]
    lengths = re.findall(rb"^#EXTINF:([\d.]+),", raw, re.M)
    if (
        not 1 <= len(segments) <= 64
        or len(segments) != len(lengths)
        or abs(sum(map(float, lengths)) - clip.seconds) > 2
    ):
        raise RuntimeError("Clip: incomplete or different recording")
    if any(not u.startswith(_HOST + "/") or not urlsplit(u).path.endswith(".ts") for u in segments):
        raise RuntimeError("Clip: unexpected segment")
    return segments


def download(page, workdir):
    from ..download.media import probe_duration
    from ..download.models import MAX_SIZE

    clip = PAGES[page]
    deadline = time.monotonic() + 40
    segments = _parts(clip, deadline)
    raw, dest = workdir / "clip.ts", workdir / "clip.m4a"
    with raw.open("wb") as out:
        for i in range(0, len(segments), 5):
            batch = [_pool.submit(_read, u, deadline, 2 * 1024 * 1024) for u in segments[i : i + 5]]
            try:
                for future in batch:
                    _, data = future.result(timeout=max(0, deadline - time.monotonic()))
                    if not data or data[0] != 0x47 or out.tell() + len(data) > MAX_SIZE:
                        raise RuntimeError("Clip: invalid segment or size")
                    out.write(data)
            finally:
                for future in batch:
                    future.cancel()
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "mpegts",
            "-i",
            str(raw),
            "-map",
            "0:a:0",
            "-c:a",
            "copy",
            str(dest),
        ],
        check=True,
        timeout=15,
    )
    duration = probe_duration(dest)
    if abs(duration - clip.seconds) > 2:
        raise RuntimeError("Clip: invalid audio duration")
    return dest, {
        "track": clip.track().title,
        "artist": clip.artist,
        "duration": round(duration),
        "extractor_key": "Universal Music",
    }
