"""selection: the plan §7 acceptance fixtures live here.

- a low-ranked batch member still survives selection (no truncation)
- a deferred article is re-discoverable next fire (defer never marks seen)
- an undated result is not dropped
- an undated result seen once does not recycle inside the dedup window
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import frontmatter

from news_digest import archive, selection
from news_digest.config import DEDUP_WINDOW_DAYS

NOW = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)


def _hit(url: str, published: datetime | None = None, provider: str = "ft") -> dict:
    return {
        "provider": provider,
        "url": url,
        "headline": f"headline {url}",
        "snippet": None,
        "published": published,
    }


def _write_archive(
    dir_: Path,
    emitted: list[str],
    filtered: list[str],
    age_days: float = 0.0,
    name: str | None = None,
) -> Path:
    """Archive fixture aged via its FILENAME timestamp (the window key)."""
    dir_.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc) - timedelta(days=age_days)
    p = dir_ / (name or archive.filename_for(ts, "AM"))
    post = frontmatter.Post("body", emitted_urls=emitted, filtered_urls=filtered, label="AM")
    p.write_text(frontmatter.dumps(post), encoding="utf-8")
    return p


# ---- plan §7: low-ranked member reaches the digest -------------------------


def test_selection_never_truncates_by_rank():
    """Result #97 of a filled batch survives selection like result #1."""
    hits = [
        _hit(f"https://news.example.com/a{i}", NOW - timedelta(hours=i % 48)) for i in range(100)
    ]
    out = selection.select("Acme", hits, seen=set(), now=NOW)
    assert len(out) == 100
    assert out[96].url == "https://news.example.com/a96"


# ---- plan §7: undated results are kept -------------------------------------


def test_undated_result_kept():
    out = selection.select("Acme", [_hit("https://x.example.com/1", None)], set(), NOW)
    assert [c.url for c in out] == ["https://x.example.com/1"]


def test_dated_floor_applied_locally():
    fresh = _hit("https://x.example.com/fresh", NOW - timedelta(days=2))
    old = _hit("https://x.example.com/old", NOW - timedelta(days=9))
    out = selection.select("Acme", [fresh, old], set(), NOW)
    assert [c.url for c in out] == ["https://x.example.com/fresh"]


def test_naive_datetime_treated_as_utc():
    naive_fresh = _hit("https://x.example.com/naive", NOW.replace(tzinfo=None) - timedelta(days=1))
    out = selection.select("Acme", [naive_fresh], set(), NOW)
    assert len(out) == 1


# ---- seen-set semantics ----------------------------------------------------


def test_seen_urls_union_emitted_and_filtered(tmp_path: Path):
    _write_archive(tmp_path, ["https://x.example.com/1"], ["https://x.example.com/2"])
    assert selection.load_seen_urls(tmp_path) == {
        "https://x.example.com/1",
        "https://x.example.com/2",
    }


def test_seen_respects_window(tmp_path: Path):
    _write_archive(tmp_path, ["https://x.example.com/new"], [])
    _write_archive(
        tmp_path,
        ["https://x.example.com/ancient"],
        [],
        age_days=DEDUP_WINDOW_DAYS + 5,
    )
    assert selection.load_seen_urls(tmp_path) == {"https://x.example.com/new"}


def test_window_keyed_on_filename_not_mtime(tmp_path: Path):
    """Both directions of the git-clone mtime trap: an out-of-window archive
    freshly checked out (new mtime) stays excluded; an in-window archive with
    a stale mtime stays included and never truncates the walk behind it."""
    _write_archive(
        tmp_path,
        ["https://x.example.com/ancient"],
        [],
        age_days=DEDUP_WINDOW_DAYS + 5,
    )  # fresh mtime from the write — filename says out-of-window
    fresh = _write_archive(tmp_path, ["https://x.example.com/fresh"], [])
    older = _write_archive(tmp_path, ["https://x.example.com/older"], [], age_days=2)
    old_clock = time.time() - (DEDUP_WINDOW_DAYS + 5) * 86400
    os.utime(fresh, (old_clock, old_clock))
    os.utime(older, (old_clock, old_clock))
    assert selection.load_seen_urls(tmp_path) == {
        "https://x.example.com/fresh",
        "https://x.example.com/older",
    }


def test_unparseable_archive_name_still_counts(tmp_path: Path):
    """Over-inclusion is the safe failure mode for a weird filename."""
    _write_archive(tmp_path, ["https://x.example.com/odd"], [], name="hand-edited.md")
    assert selection.load_seen_urls(tmp_path) == {"https://x.example.com/odd"}


def test_seen_url_not_reselected(tmp_path: Path):
    _write_archive(tmp_path, ["https://x.example.com/1"], [])
    seen = selection.load_seen_urls(tmp_path)
    out = selection.select("Acme", [_hit("https://x.example.com/1", None)], seen, NOW)
    assert out == []


# ---- plan §7: deferral is re-discoverable ----------------------------------


def test_deferred_article_rediscovered_next_fire(tmp_path: Path):
    """Deferred URLs are absent from BOTH seen-set keys, so an identical
    search hit re-enters selection on the following fire."""
    deferred_url = "https://x.example.com/deferred"
    # fire N: article was deferred -> recorded ONLY under deferred_urls
    p = tmp_path / "fire-n.md"
    post = frontmatter.Post(
        "body",
        emitted_urls=["https://x.example.com/sent"],
        filtered_urls=["https://x.example.com/junk"],
        deferred_urls=[deferred_url],
    )
    tmp_path.mkdir(parents=True, exist_ok=True)
    p.write_text(frontmatter.dumps(post), encoding="utf-8")

    seen = selection.load_seen_urls(tmp_path)
    assert deferred_url not in seen
    out = selection.select("Acme", [_hit(deferred_url, NOW - timedelta(days=3))], seen, NOW)
    assert [c.url for c in out] == [deferred_url]


# ---- plan §7: undated no-recycle inside the window -------------------------


def test_undated_does_not_recycle_within_window(tmp_path: Path):
    """An undated article filtered 20 days ago is still seen (30d window)."""
    url = "https://x.example.com/undated-evergreen"
    _write_archive(tmp_path, [], [url], age_days=20)
    seen = selection.load_seen_urls(tmp_path)
    out = selection.select("Acme", [_hit(url, None)], seen, NOW)
    assert out == []


# ---- cross-issuer dedupe ---------------------------------------------------


def test_cross_issuer_duplicate_first_surfacer_wins():
    a = selection.select("Sample Bank", [_hit("https://x.example.com/deal", None)], set(), NOW)
    b = selection.select("Example Bank", [_hit("https://x.example.com/deal", None)], set(), NOW)
    out = selection.dedupe_across_issuers(a + b)
    assert len(out) == 1
    assert out[0].issuer == "Sample Bank"
