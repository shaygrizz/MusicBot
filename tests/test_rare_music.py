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
