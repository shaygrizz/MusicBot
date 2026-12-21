"""Offline catalog and provider fixtures only. These tests never contact a service."""

import runpy
from pathlib import Path

import pytest

from musicbot.search import engine
from musicbot.search.catalogs import canon_relevant
from musicbot.search.fetch import reject_reason
from musicbot.search.models import Canon, is_lazy
from musicbot.search.ranking import merge, verify
from musicbot.search.text import clean_query, query_tokens

# tools/ is excluded from the installed distribution.
benchmark = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools" / "rare_music.py"))
TRACKS = benchmark["TRACKS"]
matches = benchmark["matches"]


@pytest.mark.parametrize("case", list(TRACKS))
def test_rare_track_outranks_truncated_upload_and_unrelated_hit(case, result):
    artist, title, raw = TRACKS[case]
    query = clean_query(raw)
    # All lengths and source responses below are synthetic.
    reference = Canon(artist, title, 217)
    assert canon_relevant(reference, query_tokens(query))
    wrong = result("Unrelated", "Other Artist", 217, source="top")
    original = result(title, artist, 218, source="sc")
    clip = result(title, artist, 50, source="top")
    hits = merge([clip, wrong, original], [reference], query, 8)
    assert hits[0].url == original.url
    assert hits[0].verified and matches(TRACKS[case], hits[0])
    assert all(r.url != clip.url or (not r.exact and not r.verified) for r in hits)
    assert reject_reason(original, clip, loose=True)


@pytest.mark.parametrize("suffix", ["(Remix)", "[Live]", "(Slowed + Reverb)", "(кавер)"])
def test_same_length_variant_cannot_be_renamed_to_original(result, suffix):
    artist, title, query = TRACKS["kuunatic"]
    altered = result(f"{title} {suffix}", artist, 216, source="top")
    original = result(title, artist, 216, source="ytm")
    hits = merge([altered, original], [Canon(artist, title, 216)], query, 8)
    assert hits[0].url == original.url and hits[0].exact
    retained = next(r for r in hits if r.url == altered.url)
    assert not retained.verified and not retained.exact
    assert suffix in retained.title


def test_short_artist_does_not_match_an_unrelated_performer(result):
    artist, title, query = TRACKS["cantopop"]
    reference = Canon(artist, title, 201)
    wrong = result(title, "王子", 201, source="top")
    original = result(title, artist, 201, source="ytm")
    assert verify(wrong, [reference]) is None
    hits = merge([wrong, original], [reference], query, 8)
    assert hits[0].url == original.url and hits[0].exact
    by_title = merge([wrong, original], [reference], title, 8)
    assert any(r.artist == "王子" and not r.verified for r in by_title)


def test_short_script_tokens_survive_deep_search_without_catalog(result):
    source = result("紅豆", "王菲", 231, source="sc")
    other = result("紅豆", "王子", 231, source="sc")
    hits = merge([other, source], [], "王菲 紅豆", 8, strict=False)
    assert [r.url for r in hits] == [source.url]


def test_benchmark_rejects_other_versions_and_unrelated_artists(result):
    track = TRACKS["cornelius"]
    assert matches(track, result("Kora - Cornelius Remix", "GoGo Penguin, Cornelius"))
    assert not matches(track, result("Kora", "GoGo Penguin"))
    assert not matches(track, result("Kora (Other Remix)", "GoGo Penguin"))
    assert not matches(track, result("Kora (Cornelius Remix)", "Other Artist"))


@pytest.mark.parametrize("deep", [True, False])
async def test_catalog_only_vs_independent_source(monkeypatch, result, deep):
    artist, title, query = TRACKS["tuareg"]
    catalog = [Canon(artist, title, 230)]
    source = []

    async def lookup(fn, *args):
        if fn is engine.itunes:
            return catalog
        if fn is engine.search_soundcloud:
            return source
        return []

    monkeypatch.setattr(engine, "safe_call", lookup)
    out = await engine._search_impl(query, 8, deep)
    assert out.partial and out.hint and is_lazy(out.results[0].url)
    catalog.clear()
    source.append(result(title, artist, 230, source="sc"))
    out = await engine._search_impl(query, 8, deep)
    assert out.results[0].url == source[0].url
    assert not out.results[0].verified and not out.results[0].exact


def test_expanded_benchmark_runs_all_synthetic_queries():
    cases = benchmark["suite"]()
    summary = benchmark["validate"](cases)
    assert summary["offline"] and summary["queries"] == 1000 and summary["recordings"] == 200
    assert summary["groups"] == {
        "popular": 150,
        "ru": 100,
        "european": 100,
        "asian": 100,
        "underground": 150,
        "remix": 100,
        "ost": 100,
        "archive": 100,
        "independent": 100,
    }
    by_variant = summary["synthetic_top1_by_variant"]
    assert by_variant["full"] == by_variant["reverse"] == by_variant["title"] == 200
    assert by_variant["artist_typo"] >= 196 and by_variant["title_typo"] >= 198
    assert sum(by_variant.values()) == summary["synthetic_top1_total"]
    assert cases["european.01.full"][:2] == ("Silly", "Ich sag nicht ja")


def test_suite_sampling_is_reproducible_across_categories():
    cases = benchmark["suite"]()
    sample = benchmark["sample_cases"]
    first = sample(cases, 9, 42)
    assert len(first) == len({key.split(".")[0] for key in first}) == 9
    assert first == sample(cases, 9, 42)
    assert first != sample(cases, 9, 43)
    assert sample(first, 20, 42) == first


async def test_live_benchmark_pauses_and_stops_on_empty_results(monkeypatch, capsys):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from musicbot import db

    run = benchmark["run"]
    measure, sleep = AsyncMock(), AsyncMock()
    monkeypatch.setitem(run.__globals__, "measure", measure)
    monkeypatch.setattr(db, "init_db", AsyncMock())
    monkeypatch.setitem(run.__globals__, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(engine, "_background", set())
    assert await run(SimpleNamespace(interval=5, fetch=False), TRACKS) == 1
    assert measure.await_count == 3 and sleep.await_count == 2
    assert all(call.args == (5,) for call in sleep.await_args_list)
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary["stopped_early"] and summary["cases"] == 3
    assert summary["metadata_hits"] == 0 and summary["files_ok"] is None
