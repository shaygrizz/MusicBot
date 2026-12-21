"""From the repository root, run python -m tools.rare_music --list or --live.

--validate runs 1,000 offline ranking checks with synthetic results.
--suite --live samples nine cases. Use --group european --case european.01.full
for Silly. Live mode stops after three consecutive empty or failed searches.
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
import random
import re
import shutil
import tempfile
import time
from collections import Counter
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


def typo(text):
    """Drop one letter in a long word, repeat a key on short names/titles."""
    word = max(re.finditer(r"[^\W_]+", text), key=lambda m: len(m.group()))
    pos = word.start() + len(word.group()) // 2
    return text[:pos] + text[pos + 1 :] if len(word.group()) >= 4 else text[: pos + 1] + text[pos:]


def suite():
    cases = {}
    group = ""
    for line in Path(__file__).with_name("music_cases.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("["):
            group, index = line[1:-1], 0
            continue
        artist, title = line.split("|")
        index += 1
        queries = {
            "full": f"{artist} {title}",
            "reverse": f"{title} {artist}",
            "title": title,
            "artist_typo": f"{typo(artist)} {title}",
            "title_typo": f"{artist} {typo(title)}",
        }
        for kind, query in queries.items():
            cases[f"{group}.{index:02}.{kind}"] = artist, title, query
    return cases


def validate(cases):
    """Exercise local filters with a correct source candidate, a clip and an unrelated result."""
    from musicbot.download import SearchResult
    from musicbot.search.catalogs import canon_relevant
    from musicbot.search.models import Canon
    from musicbot.search.ranking import merge
    from musicbot.search.text import clean_query, query_tokens

    totals = Counter()
    accepted = Counter()
    top = Counter()
    by_variant = Counter()
    queries = set()
    recordings = set()
    for key, (artist, title, query) in cases.items():
        group = key.split(".")[0]
        q = clean_query(query)
        if not q or q.casefold() in queries:
            raise ValueError(f"Empty or duplicate normalized query: {key}")
        queries.add(q.casefold())
        recordings.add((artist, title))
        totals[group] += 1
        canon = Canon(artist, title, 217)
        refs = [canon] if canon_relevant(canon, query_tokens(q)) else []
        accepted[group] += int(bool(refs))
        pool = [
            SearchResult("", title, artist, 50, "clip", source="top"),
            SearchResult("", "Unrelated", "Other Artist", 217, "wrong", source="top"),
            SearchResult("", title, artist, 218, "target", source="sc"),
        ]
        hits = merge(pool, refs, q, 8)
        matched = bool(hits) and hits[0].url == "target" and matches(cases[key], hits[0])
        top[group] += int(matched)
        by_variant[key.rsplit(".", 1)[-1]] += int(matched)
    return {
        "offline": True,
        "recordings": len(recordings),
        "queries": len(queries),
        "groups": totals,
        "synthetic_catalog_accepted": accepted,
        "synthetic_ranked_first": top,
        "synthetic_top1_total": sum(top.values()),
        "synthetic_top1_by_variant": by_variant,
    }


def sample_cases(cases, limit, seed):
    """Round-robin across shuffled categories, deterministic for a given seed."""
    rng = random.Random(seed)
    buckets = {}
    for key in cases:
        buckets.setdefault(key.split(".")[0], []).append(key)
    for bucket in buckets.values():
        rng.shuffle(bucket)
    groups = list(buckets)
    rng.shuffle(groups)
    selected = {}
    while len(selected) < min(limit, len(cases)):
        for group in groups:
            if buckets[group]:
                key = buckets[group].pop()
                selected[key] = cases[key]
                if len(selected) == limit:
                    break
    return selected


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


async def run(args, cases):
    from musicbot import db

    await db.init_db()
    rows = []
    empty = 0
    for case, track in cases.items():
        if rows:
            await asyncio.sleep(args.interval)
        row = {"case": case, "rank": None, "file_ok": None}
        try:
            await measure(track, args, row)
        except Exception as exc:
            row["error"] = type(exc).__name__
        rows.append(row)
        print(json.dumps(row), flush=True)
        empty = 0 if row.get("results") else empty + 1
        if empty == 3:
            break
    from musicbot.search import engine

    if engine._background:
        await asyncio.gather(*engine._background)
    ms = sorted(r["search_ms"] for r in rows if "search_ms" in r)
    hits = sum(r["rank"] is not None for r in rows)
    print(
        json.dumps(
            {
                "requested": len(cases),
                "cases": len(rows),
                "metadata_hits": hits,
                "catalog_only": sum(r.get("source") == "catalog_only" for r in rows),
                "stopped_early": len(rows) < len(cases),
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
    parser.add_argument("--case", help="one case ID from --list or --suite --list")
    parser.add_argument("--suite", action="store_true", help="use 1000 queries across 200 recordings")
    parser.add_argument("--group", help="one suite category, for example ost or remix")
    parser.add_argument("--validate", action="store_true", help="run the synthetic suite offline")
    parser.add_argument("--limit", type=int, default=9, help="suite live sample size (1–30)")
    parser.add_argument("--seed", type=int, default=42, help="repeatable suite sampling")
    parser.add_argument("--interval", type=float, default=5, help="seconds between searches (at least 5)")
    parser.add_argument("--sample", type=Path, help="run a local clip through Shazam for the selected case")
    parser.add_argument("--fetch", action="store_true", help="test a permitted download for the selected case")
    args = parser.parse_args()
    if not 1 <= args.limit <= 30 or not math.isfinite(args.interval) or args.interval < 5:
        parser.error("Use --limit 1..30 and --interval >= 5")
    expanded = args.suite or args.validate or args.group
    cases = suite() if expanded else TRACKS
    if args.group:
        cases = {k: v for k, v in cases.items() if k.startswith(args.group + ".")}
    if args.case:
        cases = {k: v for k, v in cases.items() if k == args.case}
    if not cases:
        parser.error("Unknown case or group. See --list or --suite --list")
    if args.validate:
        print(json.dumps(validate(cases)))
        return 0
    if args.list:
        for key, (_, _, query) in cases.items():
            print(key, query)
        return 0
    if not args.live or ((args.fetch or args.sample) and not args.case):
        parser.error("--live required. Select one --case for --sample or --fetch")
    if expanded:
        cases = sample_cases(cases, args.limit, args.seed)
    if args.sample:
        args.sample = args.sample.resolve(strict=True)
    # Set before importing musicbot. Downloads use a relative directory separate from DATA_DIR.
    with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
        os.environ["DATA_DIR"] = tmp
        return asyncio.run(run(args, cases))


if __name__ == "__main__":
    raise SystemExit(main())
