"""render + archive: story entries, labels, sibling links, and roundtrip."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import frontmatter as fm

from news_digest import archive, render, selection
from news_digest.schemas import Candidate, Retrieved, SourceState

NOW = datetime(2026, 7, 29, 23, 30, tzinfo=timezone.utc)
PREV_FIRE = NOW - timedelta(hours=12)


def _emitted(
    issuer: str,
    url: str,
    disposition: str = "full",
    snippet: str | None = None,
    **story: Any,
) -> Retrieved:
    r = Retrieved(
        candidate=Candidate(
            issuer=issuer,
            provider="ft",
            url=url,
            headline=f"Story {url}",
            snippet=snippet,
            published=datetime(2026, 7, 29, 8, 0, tzinfo=timezone.utc),
        ),
        disposition=disposition,
        word_count=400 if disposition == "full" else 90,
        **story,
    )
    if disposition == "full":
        r.bullets = ["a fact", "another fact", "third fact"]
        r.relevance = "held position"
    return r


def _footer(**over: Any) -> render.Footer:
    base: dict[str, Any] = {
        "n_issuers": 25,
        "n_candidates": 900,
        "n_new": 9,
        "n_material": 5,
        "n_selected": 3,
        "n_articles": 4,
        "n_repeats": 2,
        "n_summarised": 1,
        "n_source_limited": 2,
        "n_deferred": 0,
        "n_filtered": 4,
        "source_issues": [],
        "session_issues": [],
        "skiplist": [],
        "synth_provider": "claude",
        "label": "AM",
        "run_id": "testrun1",
        "prev_fire_ts": PREV_FIRE,
    }
    base.update(over)
    return render.Footer(**base)


def _groups() -> list[render.IssuerGroup]:
    emitted = [
        _emitted("Example Bank", "https://x.example.com/u1"),
        _emitted(
            "Example Bank",
            "https://x.example.com/u2",
            "unretrieved",
            "  Publisher   context for the unavailable article.  ",
        ),
        _emitted("Acme", "https://x.example.com/n1", "unretrieved", "Listing context."),
    ]
    return render.group_by_issuer(emitted, {"Example Bank": "example-bank", "Acme": None})


def test_groups_ordered_by_count_desc():
    groups = _groups()
    assert [g.issuer for g in groups] == ["Example Bank", "Acme"]


def test_subject_counts_stories():
    s = render.subject("AM", "2026-07-29", _groups())
    assert s == "📰 Portfolio news AM — 2 companies, 3 stories (2026-07-29)"
    one = render.group_by_issuer([_emitted("Acme", "https://x.example.com/1")], {"Acme": None})
    assert "1 company, 1 story " in render.subject("AM", "2026-07-29", one)


def test_email_html_marks_dispositions():
    html = render.email_html(_groups(), _footer(), "2026-07-29")
    assert "[teaser" not in html
    assert "[unretrieved]" in html
    assert "a fact" in html
    assert "Why it matters:" in html
    assert "3 stories across 2 companies (4 articles)" in html
    assert "1 fully summarised · 2 source-limited · 2 repeats suppressed" in html
    assert ("Publisher snippet:</em> Publisher context for the unavailable article.") in html


def test_email_sibling_outlet_links():
    story = _emitted(
        "Acme",
        "https://x.example.com/primary",
        siblings=[
            Candidate(
                issuer="Acme",
                provider="cnbc",
                url="https://x.example.com/cnbc",
                headline="same story",
                snippet=None,
                published=None,
            ),
            Candidate(
                issuer="Acme",
                provider="wsj",
                url="https://x.example.com/wsj",
                headline="same story",
                snippet=None,
                published=None,
            ),
        ],
    )
    groups = render.group_by_issuer([story], {"Acme": None})
    html = render.email_html(groups, _footer(), "2026-07-29")
    assert 'also: <a href="https://x.example.com/cnbc"' in html
    assert ">CNBC ↗</a>" in html and ">WSJ ↗</a>" in html
    md = render.archive_md(groups, _footer(), "2026-07-29")
    assert "[CNBC](https://x.example.com/cnbc)" in md and "[WSJ](https://x.example.com/wsj)" in md


def test_update_badge_rendered():
    story = _emitted("Acme", "https://x.example.com/1", novelty="update")
    fresh = _emitted("Acme", "https://x.example.com/2", novelty="new")
    groups = render.group_by_issuer([story, fresh], {"Acme": None})
    html = render.email_html(groups, _footer(), "2026-07-29")
    assert html.count(">update</span>") == 1
    md = render.archive_md(groups, _footer(), "2026-07-29")
    assert md.count("*(update)*") == 1


def test_first_seen_label_only_for_pre_sweep_stories():
    old_story = _emitted("Acme", "https://x.example.com/old")
    old_story.candidate.published = PREV_FIRE - timedelta(days=2)
    boundary = _emitted("Acme", "https://x.example.com/edge")
    boundary.candidate.published = PREV_FIRE  # not older -> no label
    undated = _emitted("Acme", "https://x.example.com/undated")
    undated.candidate.published = None
    groups = render.group_by_issuer([old_story, boundary, undated], {"Acme": None})
    html = render.email_html(groups, _footer(), "2026-07-29")
    expected = (
        f"first seen this sweep · published {(PREV_FIRE - timedelta(days=2)).date().isoformat()}"
    )
    assert html.count("first seen this sweep") == 1
    assert expected in html
    # retrieved date wins over the search date when present
    old_story.retrieved_published = NOW - timedelta(hours=1)
    html = render.email_html(groups, _footer(), "2026-07-29")
    assert "first seen this sweep" not in html
    # no anchor at all (seed/missing archive) -> no labels
    old_story.retrieved_published = None
    html = render.email_html(groups, _footer(prev_fire_ts=None), "2026-07-29")
    assert "first seen this sweep" not in html


def test_publisher_snippet_is_bounded_and_not_shown_for_summarised_article():
    unavailable = _emitted(
        "Acme",
        "https://x.example.com/unavailable",
        "unretrieved",
        "<script>" + "x" * 600,
    )
    full = _emitted("Acme", "https://x.example.com/full", "full", "must not appear")
    groups = render.group_by_issuer([unavailable, full], {"Acme": None})

    html = render.email_html(
        groups,
        _footer(n_selected=2, n_summarised=1, n_source_limited=1),
        "2026-07-29",
    )

    assert "&lt;script&gt;" in html
    assert "<script>" not in html
    assert "x" * 491 + "…" in html
    assert "must not appear" not in html


def test_email_footer_flags():
    html = render.email_html(
        _groups(),
        _footer(
            skiplist=["ft"],
            n_deferred=3,
            source_issues=[
                SourceState("economist", "failed", "challenge"),
                SourceState("search", "failed", "Alpha: 1/1 query variants failed"),
                SourceState("search", "failed", "Beta: 1/1 query variants failed"),
            ],
            session_issues=[
                SourceState(
                    "bloomberg",
                    "stale",
                    "2 renewal failures; last=transport",
                )
            ],
        ),
        "2026-07-29",
    )
    assert "Coverage note:" in html
    assert "FT session unavailable" in html
    assert "partial search issues (ECONOMIST)" in html
    assert "2 companies had search errors" in html
    assert "session health: BLOOMBERG stale" in html
    assert "3 deferred to next fire" in html
    assert "3 stories (4 articles)" in html
    assert "2 repeats suppressed" in html
    assert "vault archive" not in html
    assert "<!-- FOOTER_LINKS -->" in html


def test_groups_ordered_by_breaking_materiality_over_stale_story_count():
    stale_time = PREV_FIRE - timedelta(days=3)
    fresh_time = NOW - timedelta(hours=1)
    stale_bulk = [_emitted("Backlog Co", f"https://x.example.com/old-{i}") for i in range(4)]
    for item in stale_bulk:
        item.candidate.published = stale_time
        item.candidate.score = 4

    breaking = _emitted("Breaking Co", "https://x.example.com/break")
    breaking.candidate.published = fresh_time
    breaking.candidate.score = 5

    groups = render.group_by_issuer(
        [*stale_bulk, breaking],
        {"Backlog Co": None, "Breaking Co": None},
        prev_fire_ts=PREV_FIRE,
    )
    assert [g.issuer for g in groups] == ["Breaking Co", "Backlog Co"]
    assert groups[0].anchor_id == "issuer-breaking-co"


def test_highlights_box_and_local_timestamps_in_email_html():
    stories = [
        _emitted(
            "Alpha", "https://x.example.com/a1", gist="Alpha raised full-year guidance by 12%."
        ),
        _emitted(
            "Beta",
            "https://x.example.com/b1",
            gist="Beta cleared final merger approval.",
            novelty="update",
        ),
        _emitted(
            "Gamma", "https://x.example.com/g1", gist="Gamma supplier lowered 2031 margin target."
        ),
    ]
    stories[0].candidate.score = 5
    stories[1].candidate.score = 5
    stories[2].candidate.score = 3
    groups = render.group_by_issuer(stories, {}, prev_fire_ts=PREV_FIRE)
    html = render.email_html(
        groups,
        _footer(n_selected=3, n_summarised=3, n_source_limited=0),
        "2026-07-29",
        timezone_name="Europe/Berlin",
    )
    assert "Key developments" in html
    assert "Alpha raised full-year guidance by 12%." in html
    assert "Beta cleared final merger approval." in html
    # Score-3 story stays out of highlights
    assert "Gamma supplier lowered 2031 margin target." not in html
    # Local Berlin summer time (08:00 UTC -> 10:00 CEST)
    assert "2026-07-29 10:00 CEST" in html
    # Responsive dark-mode shell & jump pills
    assert "prefers-color-scheme:dark" in html
    assert 'href="#issuer-alpha"' in html
    assert '<h2 id="issuer-alpha"' in html


def test_archive_md_has_wiki_links():
    md = render.archive_md(
        _groups(),
        _footer(
            session_issues=[
                SourceState(
                    "bloomberg",
                    "stale",
                    "2 renewal failures; last=transport",
                )
            ]
        ),
        "2026-07-29",
    )
    assert "[[example-bank]]" in md
    assert "## Acme" in md
    assert "*Publisher snippet:* Listing context." in md
    assert "Provider session health: bloomberg=stale" in md


def test_archive_roundtrip_feeds_selection_and_registry(tmp_path: Path):
    """What archive.write records, the next fire's loaders must read back."""
    from news_digest import registry

    story = _emitted(
        "Example Bank",
        "https://x.example.com/sent",
        siblings=[
            Candidate(
                issuer="Example Bank",
                provider="cnbc",
                url="https://x.example.com/sent2",
                headline="same story",
                snippet=None,
                published=None,
            ),
        ],
        story_key="example-sample-takeover",
        novelty="new",
        gist="Example Bank bid for Sample Bank.",
    )
    path = archive.write(
        tmp_path,
        archive.filename_for(NOW, "AM"),
        {
            "ts": NOW.isoformat(),
            "label": "AM",
            "emitted_urls": ["https://x.example.com/sent", "https://x.example.com/sent2"],
            "filtered_urls": ["https://x.example.com/junk"],
            "deferred_urls": ["https://x.example.com/later"],
            "stories": registry.to_frontmatter([story], NOW),
        },
        "body",
    )
    assert path.name == "2026-07-29T233000Z-AM.md"
    seen = selection.load_seen_urls(tmp_path, now=NOW)
    # every member URL of the story is seen; deferred stays out — plan §4.2
    assert seen == {
        "https://x.example.com/sent",
        "https://x.example.com/sent2",
        "https://x.example.com/junk",
    }
    assert "https://x.example.com/later" not in seen
    records = registry.load(tmp_path, now=NOW)["Example Bank"]
    assert records[0].key == "example-sample-takeover"
    assert records[0].gist == "Example Bank bid for Sample Bank."
    assert records[0].urls == ("https://x.example.com/sent", "https://x.example.com/sent2")
    # file parses as valid frontmatter for Obsidian
    post = fm.load(path)
    assert post.metadata["label"] == "AM"
