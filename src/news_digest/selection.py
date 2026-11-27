"""Local selection: the seen-set is the sole novelty authority.

Search results arrive with NO date filter (see newsclip_client.search); this
module keeps a result iff its URL is not in the seen-set AND it is undated or
published within DATE_FLOOR_DAYS. Undated results are deliberately kept — a
newsclip-side date bound silently drops them.

The seen-set unions `emitted_urls` + `filtered_urls` frontmatter from archive
files of the trailing DEDUP_WINDOW_DAYS, selected by FILENAME timestamp
(archive.files_in_window) — the vault is a git clone, so mtimes are not
content-stable. The window must exceed the date floor for dated results; its
real sizing driver is undated results, which bypass the floor and would
recycle into the digest each time the window expired (plan §4.5). The
post-retrieval floor in main.py closes the dated-at-retrieval case.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import frontmatter

from . import archive
from .config import DATE_FLOOR_DAYS, DEDUP_WINDOW_DAYS
from .schemas import Candidate

logger = logging.getLogger("news_digest.selection")

_SEEN_KEYS = ("emitted_urls", "filtered_urls")


def load_seen_urls(
    archive_dir: Path,
    window_days: int = DEDUP_WINDOW_DAYS,
    *,
    now: datetime | None = None,
) -> set[str]:
    """Union of emitted+filtered URLs from archives inside the dedup window.

    `now` is the run clock, threaded through exactly as registry.load does:
    the seen-set and the story registry must agree on which archives are
    "recent", or a run with a pinned clock (a replay, a forced re-fire, the
    end-to-end tests) dedups against wall-clock while it registers against
    the run — and the seen-set silently comes back empty once the fixtures
    age past DEDUP_WINDOW_DAYS. That is exactly how three tests here rotted.
    """
    seen: set[str] = set()
    for f in archive.files_in_window(archive_dir, window_days, now=now):
        try:
            post = frontmatter.load(f)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "selection.parse_fail",
                extra={"extras": {"file": str(f), "error": str(exc)[:200]}},
            )
            continue
        for key in _SEEN_KEYS:
            urls = post.metadata.get(key) or []
            if isinstance(urls, list):
                seen.update(str(u) for u in urls if u)
    return seen


def load_deferred_failure_counts(
    archive_dir: Path,
    window_days: int = DEDUP_WINDOW_DAYS,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Count prior deferred retrieval failures per URL inside the dedup window.

    Used to rotate previously failed opening members behind untried siblings on
    subsequent fires without placing deferred URLs into the seen-set.
    """
    counts: dict[str, int] = {}
    for f in archive.files_in_window(archive_dir, window_days, now=now):
        try:
            post = frontmatter.load(f)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "selection.parse_fail",
                extra={"extras": {"file": str(f), "error": str(exc)[:200]}},
            )
            continue
        urls = post.metadata.get("deferred_failed_urls") or []
        if isinstance(urls, list):
            for u in urls:
                if u:
                    key = str(u)
                    counts[key] = counts.get(key, 0) + 1
    return counts


def has_prior_archive(archive_dir: Path) -> bool:
    return archive_dir.exists() and any(archive_dir.glob("*.md"))


def in_window(published: datetime | None, now: datetime) -> bool:
    """Local date floor: undated results pass; dated must be recent."""
    if published is None:
        return True
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    return published >= now - timedelta(days=DATE_FLOOR_DAYS)


def select(
    issuer: str,
    hits: list[dict],
    seen: set[str],
    now: datetime | None = None,
) -> list[Candidate]:
    """Filter one issuer's search hits into new candidates.

    Never truncates: every batch member that is new and in-window survives,
    regardless of provider rank (the cap is applied later, after triage).
    """
    now = now or datetime.now(timezone.utc)
    out: list[Candidate] = []
    for h in hits:
        url = h["url"]
        if url in seen:
            continue
        if not in_window(h.get("published"), now):
            continue
        out.append(
            Candidate(
                issuer=issuer,
                provider=h.get("provider", "?"),
                url=url,
                headline=h.get("headline", ""),
                snippet=h.get("snippet"),
                published=h.get("published"),
            )
        )
    return out


def dedupe_across_issuers(candidates: list[Candidate]) -> list[Candidate]:
    """Collapse cross-issuer duplicates by URL: first surfacing issuer wins."""
    seen_urls: set[str] = set()
    out: list[Candidate] = []
    for c in candidates:
        if c.url in seen_urls:
            continue
        seen_urls.add(c.url)
        out.append(c)
    return out
