"""registry: the cross-digest story memory read from archive frontmatter."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from news_digest import archive, registry
from news_digest.schemas import Candidate, Retrieved

NOW = datetime(2026, 8, 13, 12, 0, tzinfo=timezone.utc)


def _story(
    key: str = "acme-factory-financing",
    issuer: str = "Acme",
    gist: str = "Acme and Example Partners finance a fictional $7bn factory.",
    emitted_at: datetime = NOW,
    urls: list[str] | None = None,
    **extra: object,
) -> dict:
    return {
        "key": key,
        "issuer": issuer,
        "novelty": "new",
        "gist": gist,
        "headline": f"headline for {key}",
        "urls": urls or [f"https://x.example.com/{key}"],
        "published": (emitted_at - timedelta(hours=3)).isoformat(),
        "emitted_at": emitted_at.isoformat(),
        **extra,
    }


def _write_fire(dir_: Path, age_days: float, stories: list[dict]) -> Path:
    ts = NOW - timedelta(days=age_days)
    return archive.write(
        dir_,
        archive.filename_for(ts, "AM"),
        {"ts": ts.isoformat(), "stories": stories, "emitted_urls": []},
        "body",
    )


def _retrieved(
    story_key: str = "acme-factory-financing",
    gist: str | None = "Story so far.",
    siblings: int = 1,
    disposition: str = "full",
) -> Retrieved:
    return Retrieved(
        candidate=Candidate(
            issuer="Acme",
            provider="cnbc",
            url="https://x.example.com/primary",
            headline="Primary headline",
            snippet=None,
            published=NOW - timedelta(hours=2),
        ),
        disposition=disposition,
        story_key=story_key,
        novelty="new",
        gist=gist,
        siblings=[
            Candidate(
                issuer="Acme",
                provider="wsj",
                url=f"https://x.example.com/sib{i}",
                headline="Sibling",
                snippet=None,
                published=None,
            )
            for i in range(siblings)
        ],
    )


# ---- round-trip -------------------------------------------------------------


def test_roundtrip_through_archive_write(tmp_path: Path):
    _write_fire(tmp_path, 1, [_story(emitted_at=NOW - timedelta(days=1))])
    got = registry.load(tmp_path, now=NOW)
    assert set(got) == {"Acme"}
    rec = got["Acme"][0]
    assert rec.key == "acme-factory-financing"
    assert rec.gist.startswith("Acme and Example Partners")
    assert rec.urls == ("https://x.example.com/acme-factory-financing",)
    assert rec.emitted_at == NOW - timedelta(days=1)
    assert rec.published is not None


def test_to_frontmatter_roundtrips_via_load(tmp_path: Path):
    entries = registry.to_frontmatter([_retrieved()], NOW)
    _write_fire(tmp_path, 0, entries)
    rec = registry.load(tmp_path, now=NOW)["Acme"][0]
    assert rec.gist == "Story so far."
    assert rec.urls == ("https://x.example.com/primary", "https://x.example.com/sib0")
    assert rec.emitted_at == NOW


# ---- merge across fires ------------------------------------------------------


def test_merge_same_story_newest_gist_wins_urls_union(tmp_path: Path):
    _write_fire(
        tmp_path,
        5,
        [
            _story(
                gist="Initial: deal unveiled.",
                emitted_at=NOW - timedelta(days=5),
                urls=["https://x.example.com/old1"],
            )
        ],
    )
    _write_fire(
        tmp_path,
        1,
        [
            _story(
                gist="Update: Example regulator flags the structure.",
                emitted_at=NOW - timedelta(days=1),
                urls=["https://x.example.com/new1"],
            )
        ],
    )
    got = registry.load(tmp_path, now=NOW)["Acme"]
    assert len(got) == 1
    assert got[0].gist == "Update: Example regulator flags the structure."
    assert set(got[0].urls) == {"https://x.example.com/new1", "https://x.example.com/old1"}
    assert got[0].urls[0] == "https://x.example.com/new1"


# ---- window + cap -------------------------------------------------------------


def test_window_excludes_old_fires_by_filename(tmp_path: Path):
    _write_fire(tmp_path, 20, [_story(key="stale-story")])
    _write_fire(tmp_path, 2, [_story(key="fresh-story")])
    got = registry.load(tmp_path, window_days=14, now=NOW)
    assert [r.key for r in got["Acme"]] == ["fresh-story"]


def test_per_issuer_cap_keeps_newest(tmp_path: Path):
    stories = [
        _story(key=f"story-{i}", emitted_at=NOW - timedelta(days=i, hours=1)) for i in range(6)
    ]
    _write_fire(tmp_path, 1, stories)
    got = registry.load(tmp_path, max_per_issuer=4, now=NOW)["Acme"]
    assert [r.key for r in got] == ["story-0", "story-1", "story-2", "story-3"]


# ---- degradation ---------------------------------------------------------------


def test_malformed_entries_skipped_not_fatal(tmp_path: Path):
    _write_fire(
        tmp_path,
        1,
        [
            "not-a-mapping",  # wrong type
            {"key": "no-gist", "issuer": "Acme", "emitted_at": NOW.isoformat()},
            _story(key="good-story"),
            _story(key="bad-date", emitted_at=NOW) | {"emitted_at": "not-a-date"},
        ],
    )
    got = registry.load(tmp_path, now=NOW)
    assert [r.key for r in got["Acme"]] == ["good-story"]


def test_key_violating_triage_pattern_skipped(tmp_path: Path):
    """A hand-edited key the triage schema would reject must never reach the
    prompt — the model echoes keys verbatim and a bad echo aborts the fire."""
    _write_fire(
        tmp_path,
        1,
        [
            _story(key="Uppercase-Key"),
            _story(key="trailing-hyphen-"),
            _story(key="x" * 81),
            _story(key="still-good"),
        ],
    )
    got = registry.load(tmp_path, now=NOW)
    assert [r.key for r in got["Acme"]] == ["still-good"]


def test_empty_dir_and_missing_stories_key(tmp_path: Path):
    assert registry.load(tmp_path / "absent", now=NOW) == {}
    archive.write(
        tmp_path,
        archive.filename_for(NOW, "AM"),
        {"ts": NOW.isoformat(), "emitted_urls": []},
        "body",
    )
    assert registry.load(tmp_path, now=NOW) == {}


def test_stories_not_a_list_skipped(tmp_path: Path):
    archive.write(
        tmp_path,
        archive.filename_for(NOW, "AM"),
        {"ts": NOW.isoformat(), "stories": "corrupted", "emitted_urls": []},
        "body",
    )
    assert registry.load(tmp_path, now=NOW) == {}


def test_non_string_urls_dropped(tmp_path: Path):
    _write_fire(
        tmp_path,
        1,
        [
            _story(
                emitted_at=NOW - timedelta(days=1),
            )
            | {"urls": ["https://x.example.com/ok", {"nested": "map"}, 7, None]}
        ],
    )
    rec = registry.load(tmp_path, now=NOW)["Acme"][0]
    assert rec.urls == ("https://x.example.com/ok",)


def test_emitted_at_tie_newest_file_wins(tmp_path: Path):
    same_ts = NOW - timedelta(days=2)
    _write_fire(
        tmp_path,
        2,
        [
            _story(
                gist="from the OLDER file",
                emitted_at=same_ts,
            )
        ],
    )
    _write_fire(
        tmp_path,
        1,
        [
            _story(
                gist="from the NEWER file",
                emitted_at=same_ts,
            )
        ],
    )
    rec = registry.load(tmp_path, now=NOW)["Acme"][0]
    assert rec.gist == "from the NEWER file"


def test_unquoted_yaml_timestamps_parse_as_datetime(tmp_path: Path):
    """Hand-edited or re-serialized YAML can hold real datetime scalars."""
    p = tmp_path / archive.filename_for(NOW - timedelta(days=1), "AM")
    tmp_path.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "---\n"
        "stories:\n"
        "  - key: unquoted-ts-story\n"
        "    issuer: Acme\n"
        "    gist: unquoted timestamps\n"
        "    headline: h\n"
        "    urls: [https://x.example.com/1]\n"
        "    published: 2026-08-12 09:00:00\n"  # naive -> UTC
        f"    emitted_at: {NOW.strftime('%Y-%m-%d %H:%M:%S+00:00')}\n"
        "---\nbody",
        encoding="utf-8",
    )
    rec = registry.load(tmp_path, now=NOW)["Acme"][0]
    assert rec.emitted_at == NOW
    assert rec.published == datetime(2026, 8, 12, 9, 0, tzinfo=timezone.utc)


def test_broken_yaml_file_skipped(tmp_path: Path):
    _write_fire(
        tmp_path,
        1,
        [
            _story(
                key="survivor",
                emitted_at=NOW - timedelta(days=1),
            )
        ],
    )
    broken = tmp_path / archive.filename_for(NOW - timedelta(hours=2), "PM")
    broken.write_text("---\nstories: [unclosed\n---\nbody", encoding="utf-8")
    got = registry.load(tmp_path, now=NOW)
    assert [r.key for r in got["Acme"]] == ["survivor"]


# ---- to_frontmatter shape ------------------------------------------------------


def test_unretrieved_story_gets_headline_gist():
    entries = registry.to_frontmatter([_retrieved(gist=None, disposition="unretrieved")], NOW)
    assert entries[0]["gist"] == "Primary headline"


def test_unretrieved_update_keeps_prior_gist_over_headline():
    """An update that lands source-limited must not downgrade the registry's
    richer story-so-far to a bare headline (newest emitted_at wins merges)."""
    r = _retrieved(gist=None, disposition="unretrieved")
    r.novelty = "update"
    r.prior_gist = "Rich cumulative story-so-far from the last digest."
    entries = registry.to_frontmatter([r], NOW)
    assert entries[0]["gist"] == ("Rich cumulative story-so-far from the last digest.")


def test_entry_without_story_key_skipped():
    r = _retrieved()
    r.story_key = None
    assert registry.to_frontmatter([r], NOW) == []
