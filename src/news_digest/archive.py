"""Atomic write of the per-fire archive markdown into the vault.

Frontmatter carries the machine state the next fires depend on:
`emitted_urls` + `filtered_urls` feed selection.load_seen_urls, `stories`
feeds registry.load, and `filtered_detail` records score + reason so triage
suppression is auditable in Obsidian (plan §4.3).

Archive files are addressed by the timestamp in their FILENAME, never by
mtime: the vault is a git clone, and git sets mtimes at checkout time, so
mtimes are not content-stable across re-clones or node moves.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import frontmatter

from .fs import atomic_write_text

logger = logging.getLogger("news_digest.archive")


def slot_delivery(
    archive_dir: Path, day: str, label: str, *, timezone_name: str = "UTC"
) -> str | None:
    """Find prior effects in a scheduled slot, including legacy archives.

    Read under the writer lock. A malformed record for this slot fails closed:
    it may be the only evidence that mail was submitted before interruption.
    """
    states: set[str] = set()
    for path in archive_dir.glob("*.md"):
        stamp = filename_ts(path)
        if stamp is None or stamp.astimezone(ZoneInfo(timezone_name)).date().isoformat() != day:
            continue
        if not path.name.endswith(f"-{label}.md"):
            continue
        post = frontmatter.load(path)
        state = post.metadata.get("delivery")
        if state in {"sent", "attempting", "possibly_sent"}:
            states.add(state)
        elif post.metadata.get("emitted_urls") and not post.metadata.get("seed"):
            # Legacy records may predate the delivery field. Their surfaced URLs
            # are evidence of a possible effect, not permission to replay it.
            states.add("possibly_sent")
    if "sent" in states:
        return "sent"
    if states:
        return "possibly_sent"
    return None


_FILENAME_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{6}Z)")


def filename_for(now: datetime, label: str) -> str:
    """e.g. 2026-07-29T233000Z-AM.md — sorts lexically by time."""
    stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    return f"{stamp}-{label}.md"


def filename_ts(path: Path) -> datetime | None:
    """UTC timestamp encoded in an archive filename; None when unparseable."""
    m = _FILENAME_TS_RE.match(path.name)
    if m is None:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def files_in_window(
    archive_dir: Path, window_days: int, *, now: datetime | None = None
) -> list[Path]:
    """Archive files whose filename timestamp is inside the window, newest
    first. A file with an unparseable name is kept (appended last, with a
    warning): over-inclusion only grows the seen-set, truncation loses it.
    """
    if not archive_dir.exists():
        return []
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=window_days)
    dated: list[tuple[datetime, Path]] = []
    undated: list[Path] = []
    for f in archive_dir.glob("*.md"):
        ts = filename_ts(f)
        if ts is None:
            logger.warning(
                "archive.unparseable_filename",
                extra={"extras": {"file": str(f)}},
            )
            undated.append(f)
        elif ts >= cutoff:
            dated.append((ts, f))
    dated.sort(key=lambda pair: pair[0], reverse=True)
    return [f for _, f in dated] + sorted(undated)


def most_recent_fire_ts(archive_dir: Path) -> datetime | None:
    """Newest filename timestamp — the 'previous sweep' anchor for the
    first-seen-this-sweep label and the duplicate-fire skip."""
    if not archive_dir.exists():
        return None
    stamps = (filename_ts(f) for f in archive_dir.glob("*.md"))
    return max((ts for ts in stamps if ts is not None), default=None)


def write(
    archive_dir: Path,
    filename: str,
    frontmatter_data: dict[str, Any],
    body: str,
) -> Path:
    """Atomic write: tempfile in same dir, then os.replace()."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    target = archive_dir / filename

    post = frontmatter.Post(body, **frontmatter_data)
    rendered = frontmatter.dumps(post)
    atomic_write_text(target, rendered)

    logger.info(
        "archive.written",
        extra={"extras": {"path": str(target), "bytes": len(rendered)}},
    )
    return target


def most_recent_archive_age_minutes(archive_dir: Path) -> float | None:
    ts = most_recent_fire_ts(archive_dir)
    if ts is None:
        return None
    return (datetime.now(timezone.utc) - ts).total_seconds() / 60.0
