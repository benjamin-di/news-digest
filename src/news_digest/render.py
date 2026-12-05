"""Render fire results → HTML email body + markdown archive body.

One entry per STORY (a Retrieved carries the primary article plus sibling
outlets), grouped by company, ordered by breaking materiality first and story
count on ties.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from .schemas import Retrieved, SourceState

_PACKAGE_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_SOURCE_TEMPLATE_DIR = Path(__file__).resolve().parent.parent.parent / "templates"
_TEMPLATE_DIR = _PACKAGE_TEMPLATE_DIR if _PACKAGE_TEMPLATE_DIR.is_dir() else _SOURCE_TEMPLATE_DIR
_SNIPPET_MAX_CHARS = 500
_ANCHOR_NON_ALNUM = re.compile(r"[^a-z0-9]+")


@dataclass
class IssuerGroup:
    issuer: str
    wiki_slug: str | None
    articles: list[Retrieved] = field(default_factory=list)
    anchor_id: str = ""


@dataclass(frozen=True)
class Highlight:
    issuer: str
    anchor_id: str
    gist: str
    is_update: bool = False


@dataclass
class Footer:
    n_issuers: int
    n_candidates: int
    n_new: int
    n_material: int
    n_selected: int  # stories emitted (one entry each)
    n_articles: int  # member URLs across emitted stories
    n_repeats: int  # repeat-suppressed candidates
    n_summarised: int
    n_source_limited: int
    n_deferred: int
    n_filtered: int
    source_issues: list[SourceState]
    session_issues: list[SourceState]
    skiplist: list[str]
    synth_provider: str
    label: str
    run_id: str
    prev_fire_ts: datetime | None = None


def _published_utc(r: Retrieved) -> datetime | None:
    published = r.retrieved_published or r.candidate.published
    if published is None:
        return None
    if published.tzinfo is None:
        return published.replace(tzinfo=timezone.utc)
    return published.astimezone(timezone.utc)


def _is_fresh(r: Retrieved, prev_fire_ts: datetime | None) -> bool:
    if prev_fire_ts is None:
        return True
    published = _published_utc(r)
    if published is None:
        return True
    anchor = (
        prev_fire_ts.replace(tzinfo=timezone.utc)
        if prev_fire_ts.tzinfo is None
        else prev_fire_ts.astimezone(timezone.utc)
    )
    return published >= anchor


def _story_sort_key(r: Retrieved, prev_fire_ts: datetime | None) -> tuple[int, int, float]:
    fresh_rank = 0 if _is_fresh(r, prev_fire_ts) else 1
    score = r.candidate.score or 0
    published = _published_utc(r)
    ts = published.timestamp() if published is not None else 0.0
    return (fresh_rank, -score, -ts)


def _anchor_slug(issuer: str) -> str:
    slug = _ANCHOR_NON_ALNUM.sub("-", issuer.casefold()).strip("-")
    return f"issuer-{slug or 'company'}"


def group_by_issuer(
    emitted: list[Retrieved],
    wiki_slugs: dict[str, str | None],
    *,
    prev_fire_ts: datetime | None = None,
) -> list[IssuerGroup]:
    groups: dict[str, IssuerGroup] = {}
    for r in emitted:
        g = groups.setdefault(
            r.candidate.issuer,
            IssuerGroup(
                issuer=r.candidate.issuer,
                wiki_slug=wiki_slugs.get(r.candidate.issuer),
            ),
        )
        g.articles.append(r)

    for g in groups.values():
        g.articles.sort(key=lambda r: _story_sort_key(r, prev_fire_ts))

    def _group_sort_key(g: IssuerGroup) -> tuple[int, int, int, str]:
        fresh_scores = [r.candidate.score or 0 for r in g.articles if _is_fresh(r, prev_fire_ts)]
        max_fresh = max(fresh_scores, default=0)
        max_any = max((r.candidate.score or 0 for r in g.articles), default=0)
        return (-max_fresh, -max_any, -len(g.articles), g.issuer.casefold())

    ordered = sorted(groups.values(), key=_group_sort_key)
    used_anchors: dict[str, int] = {}
    for g in ordered:
        base = _anchor_slug(g.issuer)
        count = used_anchors.get(base, 0) + 1
        used_anchors[base] = count
        g.anchor_id = base if count == 1 else f"{base}-{count}"
    return ordered


def highlights(
    groups: list[IssuerGroup],
    *,
    prev_fire_ts: datetime | None = None,
    limit: int = 4,
    max_per_issuer: int = 2,
) -> list[Highlight]:
    """Select concise top takeaways from existing story gists (no extra LLM call)."""
    total_stories = sum(len(g.articles) for g in groups)
    if total_stories < 3:
        return []

    candidates: list[tuple[IssuerGroup, Retrieved]] = [
        (g, r) for g in groups for r in g.articles if r.gist and (r.candidate.score or 0) >= 4
    ]
    candidates.sort(key=lambda pair: _story_sort_key(pair[1], prev_fire_ts))

    picked: list[Highlight] = []
    per_issuer: dict[str, int] = {}
    for g, r in candidates:
        if len(picked) >= limit:
            break
        seen_for_issuer = per_issuer.get(g.issuer, 0)
        if seen_for_issuer >= max_per_issuer:
            continue
        per_issuer[g.issuer] = seen_for_issuer + 1
        picked.append(
            Highlight(
                issuer=g.issuer,
                anchor_id=g.anchor_id or _anchor_slug(g.issuer),
                gist=r.gist or "",
                is_update=r.novelty == "update",
            )
        )
    return picked


def coverage_summary(footer: Footer) -> str | None:
    """Concise, human-readable 1-line coverage note for email readers."""
    parts: list[str] = []
    skiplist_set = {p.lower() for p in footer.skiplist}
    if footer.skiplist:
        names = ", ".join(p.upper() for p in footer.skiplist)
        noun = "session" if len(footer.skiplist) == 1 else "sessions"
        parts.append(f"{names} {noun} unavailable")

    provider_issues = sorted(
        {s.provider.upper() for s in footer.source_issues if s.provider != "search"}
    )
    if provider_issues:
        parts.append(f"partial search issues ({', '.join(provider_issues)})")

    search_failures = [s for s in footer.source_issues if s.provider == "search"]
    if search_failures:
        n = len(search_failures)
        parts.append(
            "1 company had a search error" if n == 1 else f"{n} companies had search errors"
        )

    other_sessions = [
        f"{s.provider.upper()} {s.state}"
        for s in footer.session_issues
        if s.provider.lower() not in skiplist_set
    ]
    if other_sessions:
        parts.append(f"session health: {', '.join(other_sessions)}")

    return "; ".join(parts) if parts else None


def subject(label: str, date_str: str, groups: list[IssuerGroup]) -> str:
    n_stories = sum(len(g.articles) for g in groups)
    company_label = "company" if len(groups) == 1 else "companies"
    story_label = "story" if n_stories == 1 else "stories"
    return (
        f"📰 Portfolio news {label} — {len(groups)} {company_label}, "
        f"{n_stories} {story_label} ({date_str})"
    )


def _first_seen_label(r: Retrieved, prev_fire_ts: datetime | None) -> str | None:
    """Honest-date note for stories published before the previous sweep.

    Freshness is "new since the last email", not a date wall (plan §4.6) —
    a late find or a recovered deferral is still sent, labeled with its real
    date instead of passing as today's news. Undated stories get no label.
    """
    published = _published_utc(r)
    if prev_fire_ts is None or published is None:
        return None
    anchor = (
        prev_fire_ts.replace(tzinfo=timezone.utc)
        if prev_fire_ts.tzinfo is None
        else prev_fire_ts.astimezone(timezone.utc)
    )
    if published >= anchor:
        return None
    return f"first seen this sweep · published {published.date().isoformat()}"


def _format_local_time(published: datetime | None, timezone_name: str = "UTC") -> str:
    if published is None:
        return ""
    aware = (
        published.replace(tzinfo=timezone.utc)
        if published.tzinfo is None
        else published.astimezone(timezone.utc)
    )
    try:
        tz = ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError):
        tz = timezone.utc
    local = aware.astimezone(tz)
    tz_label = local.tzname() or "UTC"
    return f"{local.strftime('%Y-%m-%d %H:%M')} {tz_label}"


def _publisher_snippet(value: object) -> str:
    """Collapse and bound search-result context for source-limited items."""
    text = " ".join(str(value or "").split())
    if len(text) <= _SNIPPET_MAX_CHARS:
        return text
    return f"{text[: _SNIPPET_MAX_CHARS - 1].rstrip()}…"


first_seen_label = _first_seen_label
format_local_time = _format_local_time
publisher_snippet = _publisher_snippet


def _make_env(autoescape: bool) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "j2"]) if autoescape else False,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["publisher_snippet"] = _publisher_snippet
    env.filters["first_seen_label"] = _first_seen_label
    env.filters["local_time"] = _format_local_time
    return env


def email_html(
    groups: list[IssuerGroup],
    footer: Footer,
    date_str: str,
    *,
    timezone_name: str = "UTC",
) -> str:
    env = _make_env(autoescape=True)
    return env.get_template("email.html.j2").render(
        groups=groups,
        footer=footer,
        date_str=date_str,
        timezone_name=timezone_name,
        highlights=highlights(groups, prev_fire_ts=footer.prev_fire_ts),
        coverage_note=coverage_summary(footer),
    )


def archive_md(groups: list[IssuerGroup], footer: Footer, date_str: str) -> str:
    env = _make_env(autoescape=False)
    return env.get_template("archive.md.j2").render(groups=groups, footer=footer, date_str=date_str)
