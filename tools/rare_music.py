"""From the repository root, run python -m tools.rare_music --list or --live.

Live mode issues sequential cold text searches. A matching title + artist is
metadata only, even when the result has a source URL. --sample tests an owned
clip via Shazam before searching. --fetch checks for a readable audio file
only for an explicitly selected track you have permission to download.
No Telegram messages, no production cache, no audio retained.
"""

import argparse
import asyncio
import json
import math
import os
import re
import shutil
import tempfile
import time
from contextlib import chdir
from pathlib import Path

# Niche releases and controls with difficult scripts, diacritics, ambiguous titles and named remixes.
# IDs double as stable selectors. Keep the query separate from the expected catalog answer.
TRACKS = {
    "kuunatic": ("KUUNATIC", "Tītián", "kuunatic titian"),
    "tuareg": ("Mdou Moctar", "Tarhatazed", "Mdou Moctar Tarhatazed"),
    "indie": ("Хадн дадн", "Мы сегодня дома", "найди «мы сегодня дома» хадн дадн"),
    "psychedelic": ("YĪN YĪN", "One Inch Punch", "yin yin one inch punch"),
    "anatolian": ("Altın Gün", "Goca Dünya", "Altın Gün Goca Dunya"),
    "ghazal": ("Arooj Aftab", "Baghon Main", "Arooj Aftab Baghon Main"),
    "ambient": ("Gigi Masin", "Clouds", "Clouds Gigi Masin"),
    "tuvan": ("Huun-Huur-Tu", "Ancestors", "huun huur tu ancestors"),
    "jazz": ("Tigran Hamasyan", "Vardavar", "Vardavar Tigran Hamasyan"),
    "irish": ("Lankum", "The Wild Rover", "The Wild Rover Lankum"),
    "experimental": ("Hatis Noit", "Angelus Novus", "Hatis Noit Angelus Novus"),
    "modern": ("Jóhann Jóhannsson", "Fordlândia", "Johan Johannsson Fordlandia"),
    "turkish": ("Lalalar", "Yalnız Ölü Balıklar Akıntıyı Takip Eder", "Lalalar Yalnız Ölü Balıklar"),
    "japanese": ("青葉市子", "いきのこり●ぼくら", "青葉市子 いきのこりぼくら"),
    "cantopop": ("王菲", "夢中人", "王菲 夢中人"),
    "korean": ("새소년", "긴 꿈", "새소년 긴 꿈"),
    "galician": ("Baiuca", "Veleno", "Baiuca Veleno"),
    "haru": ("春ねむり", "春と修羅", "春ねむり 春と修羅"),
    "cornelius": ("GoGo Penguin", "Kora (Cornelius Remix)", "gogo penguin kora cornelius remix"),
    "massive": ("Nusrat Fateh Ali Khan", "Mustt Mustt (Massive Attack Remix)", "mustt mustt massive attack remix"),
}
ALIASES = {"青葉市子": "Ichiko Aoba", "王菲": "Faye Wong", "春ねむり": "Haru Nemuri", "새소년": "Se So Neon"}


def matches(track, result):
    from musicbot.textutil import flat

    artist, title, _ = track
    # Retain version names. Discarding parentheses would count other remixes as hits.
    got = re.sub(r"\s*\((?:official (?:audio|video)|feat\.? .+)\)$", "", result.title, flags=re.I)
    lead = re.split(r",|\s+feat\.?\s+", result.artist, flags=re.I)[0].removesuffix(" - Topic")
    names = {flat(artist), flat(ALIASES.get(artist, artist))}
    return flat(lead) in names and flat(got) == flat(title)


async def measure(track, args, row):
    from musicbot.download import MAX_SIZE, probe_duration
    from musicbot.recognize import recognize
    from musicbot.search import fetch_audio, search
    from musicbot.search.models import is_lazy

    query = track[2]
    if args.sample:
        clip = Path("clip" + args.sample.suffix).resolve()
        shutil.copyfile(args.sample, clip)
        start = time.monotonic()
        recognized = await recognize(clip)
        row["recognition_ms"] = round((time.monotonic() - start) * 1000)
        row["recognized"] = bool(recognized and matches(track, recognized))
        if not row["recognized"]:
            return
        query = f"{recognized.artist} {recognized.title}"

    start = time.monotonic()
    out = await search(query, deep=args.deep, fresh=True)
    row["search_ms"] = round((time.monotonic() - start) * 1000)
    row["results"] = len(out.results)
    row["partial"] = out.partial
    for rank, result in enumerate(out.results, 1):
        if not matches(track, result):
            continue
        row.update(rank=rank, source="catalog_only" if is_lazy(result.url) else result.source)
        if args.fetch:
            start = time.monotonic()
            downloaded = await fetch_audio(result.url, result)
            try:
                duration = probe_duration(downloaded.path)
                row["file_ms"] = round((time.monotonic() - start) * 1000)
                row["file_ok"] = (
                    0 < downloaded.path.stat().st_size <= MAX_SIZE
                    and duration > 0
                    and (not result.duration or abs(duration - result.duration) <= 20)
                )
            finally:
                downloaded.cleanup()
        return


async def run(args):
    from musicbot import db

    await db.init_db()
    rows = []
    for case in [args.case] if args.case else TRACKS:
        row = {"case": case, "rank": None, "file_ok": None}
        try:
            await measure(TRACKS[case], args, row)
        except Exception as exc:
            row["error"] = type(exc).__name__
        rows.append(row)
        print(json.dumps(row), flush=True)
    from musicbot.search import engine

    if engine._background:
        await asyncio.gather(*engine._background)
    ms = sorted(r["search_ms"] for r in rows if "search_ms" in r)
    hits = sum(r["rank"] is not None for r in rows)
    print(
        json.dumps(
            {
                "cases": len(rows),
                "metadata_hits": hits,
                "top1": sum(r["rank"] == 1 for r in rows),
                "search_p50_ms": ms[math.ceil(0.5 * len(ms)) - 1] if ms else None,
                "search_p95_ms": ms[math.ceil(0.95 * len(ms)) - 1] if ms else None,
                "files_ok": sum(r["file_ok"] is True for r in rows) if args.fetch else None,
            }
        )
    )
    return int(any("error" in r or not r["rank"] or (args.fetch and not r["file_ok"]) for r in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="print case IDs and queries offline")
    parser.add_argument("--live", action="store_true", help="send queries to music services")
    parser.add_argument("--deep", action="store_true", help="use deep search")
    parser.add_argument("--case", choices=TRACKS)
    parser.add_argument("--sample", type=Path, help="run a local clip through Shazam for the selected case")
    parser.add_argument("--fetch", action="store_true", help="test a permitted download for the selected case")
    args = parser.parse_args()
    if args.list:
        for key, (_, _, query) in TRACKS.items():
            print(key, query)
        return 0
    if not args.live or ((args.fetch or args.sample) and not args.case):
        parser.error("--live required. Select one --case for --sample or --fetch")
    if args.sample:
        args.sample = args.sample.resolve(strict=True)
    # Set before importing musicbot. Downloads use a relative directory separate from DATA_DIR.
    with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
        os.environ["DATA_DIR"] = tmp
        return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
