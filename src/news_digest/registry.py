"""Story registry: the cross-digest novelty memory.

Each fire records the stories it emitted as a `stories:` list in archive
frontmatter; later fires load the trailing REGISTRY_WINDOW_DAYS of them and
hand the gists to triage, which classifies every candidate new/update/repeat
against the stories the reader was already sent. Identity across fires is
the LLM matching gist MEANING — the `key` slug is only the token it echoes
back, so key drift degrades to one leaked repeat, never a crash.

Only emitted stories register. A filtered story was never sent, so its later
re-surfacing may legitimately emit. Malformed entries are skipped with a
warning: the registry degrades to "fewer known stories", never aborts a fire.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import frontmatter

from . import archive
from .config import REGISTRY_MAX_PER_ISSUER, REGISTRY_WINDOW_DAYS
from .schemas import Retrieved, StoryRecord

logger = logging.getLogger("news_digest.registry")

# Must match TriageItem.story_key (schemas.py): the prompt tells the model to
# echo registry keys verbatim, so a key that cannot validate as triage output
# would abort every fire until it aged out of the window. Skip it instead.
_KEY_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_KEY_MAX = 80


def _parse_dt(value: object) -> datetime | None:
    """YAML hands back datetime objects or strings depending on quoting."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _warn_malformed(source: Path, reason: str) -> None:
    logger.warning(
        "registry.malformed_entry",
        extra={"extras": {"file": str(source), "reason": reason}},
    )


def _parse_record(raw: object, source: Path) -> StoryRecord | None:
    if not isinstance(raw, dict):
        _warn_malformed(source, "not a mapping")
        return None
    key = raw.get("key")
    issuer = raw.get("issuer")
    gist = raw.get("gist")
    emitted_at = _parse_dt(raw.get("emitted_at"))
    if (
        not isinstance(key, str)
        or not key
        or not isinstance(issuer, str)
        or not issuer
        or not isinstance(gist, str)
        or not gist
        or emitted_at is None
    ):
        missing = [
            name
            for name, ok in (
                ("key", isinstance(key, str) and bool(key)),
                ("issuer", isinstance(issuer, str) and bool(issuer)),
                ("gist", isinstance(gist, str) and bool(gist)),
                ("emitted_at", emitted_at is not None),
            )
            if not ok
        ]
        _warn_malformed(source, f"missing/invalid: {', '.join(missing)}")
        return None
    if len(key) > _KEY_MAX or not _KEY_RE.match(key):
        _warn_malformed(source, f"key fails triage pattern: {key[:100]!r}")
        return None
    urls_raw = raw.get("urls") or []
    urls = (
        tuple(u for u in urls_raw if isinstance(u, str) and u) if isinstance(urls_raw, list) else ()
    )
    return StoryRecord(
        key=key,
        issuer=issuer,
        gist=gist,
        headline=str(raw.get("headline") or ""),
        urls=urls,
        published=_parse_dt(raw.get("published")),
        emitted_at=emitted_at,
    )


def load(
    archive_dir: Path,
    window_days: int = REGISTRY_WINDOW_DAYS,
    max_per_issuer: int = REGISTRY_MAX_PER_ISSUER,
    *,
    now: datetime | None = None,
) -> dict[str, list[StoryRecord]]:
    """issuer -> newest-first StoryRecords from the trailing window.

    Re-emitted stories (same issuer + key across fires) merge: the newest
    emitted_at wins gist/headline/published, URLs union.
    """
    merged: dict[tuple[str, str], StoryRecord] = {}
    for f in archive.files_in_window(archive_dir, window_days, now=now):
        try:
            post = frontmatter.load(f)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "registry.parse_fail",
                extra={"extras": {"file": str(f), "error": str(exc)[:200]}},
            )
            continue
        stories = post.metadata.get("stories") or []
        if not isinstance(stories, list):
            logger.warning(
                "registry.malformed_entry",
                extra={
                    "extras": {
                        "file": str(f),
                        "reason": "stories is not a list",
                    }
                },
            )
            continue
        for raw in stories:
            rec = _parse_record(raw, f)
            if rec is None:
                continue
            ident = (rec.issuer, rec.key)
            prior = merged.get(ident)
            if prior is None:
                merged[ident] = rec
                continue
            # Walk order is newest file first: on an emitted_at tie the
            # already-held record (newer file) must win, hence strict >.
            newest, oldest = (rec, prior) if rec.emitted_at > prior.emitted_at else (prior, rec)
            extra_urls = tuple(u for u in oldest.urls if u not in newest.urls)
            merged[ident] = StoryRecord(
                key=newest.key,
                issuer=newest.issuer,
                gist=newest.gist,
                headline=newest.headline,
                urls=newest.urls + extra_urls,
                published=newest.published or oldest.published,
                emitted_at=newest.emitted_at,
            )

    by_issuer: dict[str, list[StoryRecord]] = {}
    for rec in merged.values():
        by_issuer.setdefault(rec.issuer, []).append(rec)
    for records in by_issuer.values():
        records.sort(key=lambda r: r.emitted_at, reverse=True)
        del records[max_per_issuer:]
    return by_issuer


def to_frontmatter(emitted: list[Retrieved], now: datetime) -> list[dict]:
    """The `stories:` block for this fire: one entry per emitted story.

    Source-limited (unretrieved) stories never reach synthesis, so their
    gist falls back to the prior gist (an update must not downgrade the
    richer story-so-far the registry already holds) and then the headline —
    the registry still needs an identity for them so follow-up coverage
    registers as repeat/update, not new.
    """
    out: list[dict] = []
    for r in emitted:
        if not r.story_key:
            continue
        published = r.retrieved_published or r.candidate.published
        urls = [r.candidate.url] + [s.url for s in r.siblings]
        out.append(
            {
                "key": r.story_key,
                "issuer": r.candidate.issuer,
                "novelty": r.novelty or "new",
                "gist": r.gist or r.prior_gist or r.candidate.headline,
                "headline": r.candidate.headline,
                "urls": list(dict.fromkeys(urls)),
                "published": published.isoformat() if published else None,
                "emitted_at": now.isoformat(),
            }
        )
    return out
