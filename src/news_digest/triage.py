"""Triage: rank + cluster candidates on headline+snippet BEFORE any retrieval.

Retrieval is the expensive, risky operation (browser plane); a cap without an
ordering just truncates arbitrarily. Triage spends one cheap LLM call per
~TRIAGE_CHUNK candidates on signal search already returned for free. The same
call assigns each candidate a story_key (event identity, clustering same-event
coverage within the fire) and a novelty class against the registry gists of
stories already sent (new/update/repeat — plan §4.6).

Chunks pack whole issuers (pack_chunks): story keys are chunk-local, so one
issuer's candidates must be judged together or the same event would get two
keys and render twice.

Every chunk must succeed with exact input-ID coverage. A failed or incomplete
triage aborts the fire before retrieval, so unranked headlines can never be
misrepresented as material portfolio news.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from .config import TRIAGE_CHUNK
from .id_coverage import require_exact_id_coverage
from .ports import ModelClient
from .ports import ModelError as AgentCallError
from .schemas import Candidate, Cluster, StoryRecord, TriageOutput

logger = logging.getLogger("news_digest.triage")

_PROMPT_PATH = Path(__file__).resolve().parent.parent.parent / "prompts" / "triage.md"
_PACKAGE_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "triage.md"


def load_prompt() -> str:
    path = _PACKAGE_PROMPT_PATH if _PACKAGE_PROMPT_PATH.is_file() else _PROMPT_PATH
    return path.read_text(encoding="utf-8")


def pack_chunks(
    candidates: list[Candidate], chunk_size: int = TRIAGE_CHUNK
) -> list[list[Candidate]]:
    """Chunk without splitting an issuer: greedy first-fit over issuer groups
    sorted by (count desc, issuer asc) — deterministic regardless of the
    asyncio completion order candidates arrived in. A group larger than
    chunk_size becomes its own oversized chunk (logged, never split).
    """
    groups: dict[str, list[Candidate]] = {}
    for c in candidates:
        groups.setdefault(c.issuer, []).append(c)
    ordered = sorted(groups.values(), key=lambda g: (-len(g), g[0].issuer))
    chunks: list[list[Candidate]] = []
    for group in ordered:
        if len(group) > chunk_size:
            logger.warning(
                "triage.oversized_chunk",
                extra={
                    "extras": {
                        "issuer": group[0].issuer,
                        "n": len(group),
                    }
                },
            )
            chunks.append(list(group))
            continue
        for chunk in chunks:
            if len(chunk) + len(group) <= chunk_size:
                chunk.extend(group)
                break
        else:
            chunks.append(list(group))
    return chunks


def _chunk_payload(chunk: list[Candidate], registry: dict[str, list[StoryRecord]]) -> str:
    """Issuer-grouped payload; input_id stays chunk-local 1..N across issuers.

    recent_stories carries the registry gists the novelty judgment runs
    against — matching is by gist meaning, the key is only the identity
    token the model echoes back.
    """
    issuers: dict[str, dict] = {}
    for input_id, c in enumerate(chunk, start=1):
        entry = issuers.get(c.issuer)
        if entry is None:
            entry = issuers[c.issuer] = {
                "issuer": c.issuer,
                "recent_stories": [
                    {
                        "story_key": r.key,
                        "gist": r.gist,
                        "last_sent": r.emitted_at.date().isoformat(),
                    }
                    for r in registry.get(c.issuer, [])
                ],
                "candidates": [],
            }
        entry["candidates"].append(
            {
                "input_id": input_id,
                "source_url": c.url,
                "provider": c.provider,
                "headline": c.headline,
                "snippet": (c.snippet or "")[:500],
                "published": c.published.isoformat() if c.published else None,
            }
        )
    return json.dumps({"issuers": list(issuers.values())}, indent=2, ensure_ascii=False)


def apply_scores(chunk: list[Candidate], output: TriageOutput) -> None:
    """Copy validated fields onto candidates; IDs outside the chunk ignored."""
    by_id = {input_id: c for input_id, c in enumerate(chunk, start=1)}
    for item in output.items:
        c = by_id.get(item.input_id)
        if c is None:
            logger.warning(
                "triage.unknown_input_id",
                extra={"extras": {"input_id": item.input_id}},
            )
            continue
        c.score = item.score
        c.reason = item.reason
        c.story_key = item.story_key
        c.novelty = item.novelty


def _published_key(c: Candidate) -> datetime:
    if c.published is None:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    p = c.published
    return p if p.tzinfo else p.replace(tzinfo=timezone.utc)


def retrieval_order(candidates: list[Candidate]) -> list[Candidate]:
    """Score desc, then published desc (undated last)."""
    return sorted(
        candidates,
        key=lambda c: (-(c.score or 0), -_published_key(c).timestamp()),
    )


def build_clusters(
    material: list[Candidate], registry: dict[str, list[StoryRecord]]
) -> list[Cluster]:
    """Group material candidates by (issuer, story_key) into one story each.

    Cluster novelty is `update` when any member says update OR the key
    matches a registry story (a model that reuses a known key while claiming
    `new` contradicts itself — key reuse asserts same-event, so coerce to
    update and log). `repeat` members never reach this function.
    """
    clusters: dict[tuple[str, str], Cluster] = {}
    for c in material:
        if c.novelty == "repeat":
            # The caller partitions repeats out; if one leaks, dropping it
            # here keeps the suppression promise (it stays in the caller's
            # candidates list, so it is never lost from frontmatter).
            logger.warning(
                "triage.repeat_reached_clustering",
                extra={"extras": {"url": c.url[:200]}},
            )
            continue
        ident = (c.issuer, c.story_key or "")
        cluster = clusters.get(ident)
        if cluster is None:
            cluster = clusters[ident] = Cluster(
                issuer=c.issuer,
                story_key=c.story_key or "",
                novelty="new",
                members=[],
            )
        cluster.members.append(c)

    for cluster in clusters.values():
        cluster.members = retrieval_order(cluster.members)
        prior = next(
            (r for r in registry.get(cluster.issuer, []) if r.key == cluster.story_key),
            None,
        )
        any_update = any(m.novelty == "update" for m in cluster.members)
        if prior is not None:
            if not any_update:
                logger.warning(
                    "triage.novelty_coerced_to_update",
                    extra={
                        "extras": {
                            "issuer": cluster.issuer,
                            "story_key": cluster.story_key,
                        }
                    },
                )
            cluster.novelty = "update"
            cluster.prior = prior
        elif any_update:
            cluster.novelty = "update"
    return list(clusters.values())


def cluster_order(clusters: list[Cluster]) -> list[Cluster]:
    """Best story first: max member score desc, then newest published desc.

    Members are already best-first within each cluster (build_clusters), so
    the leading member carries the score; recency uses the newest date any
    member offers (undated-only clusters sort last in their score tier).
    """

    def _key(cluster: Cluster) -> tuple[int, float]:
        best_score = cluster.members[0].score or 0 if cluster.members else 0
        newest = max(
            (_published_key(m) for m in cluster.members),
            default=datetime.fromtimestamp(0, tz=timezone.utc),
        )
        return (-best_score, -newest.timestamp())

    return sorted(clusters, key=_key)


async def run(
    candidates: list[Candidate],
    *,
    registry: dict[str, list[StoryRecord]],
    model: ModelClient,
    run_id: str,
    timeout_seconds: int,
) -> str:
    """Score + classify every candidate or raise before retrieval starts."""
    system_prompt = load_prompt()
    provider_used = "none"

    for i, chunk in enumerate(pack_chunks(candidates)):
        result = await model.call_json(
            user_prompt=_chunk_payload(chunk, registry),
            system_prompt=system_prompt,
            model_cls=TriageOutput,
            run_id=f"{run_id}-triage-{i}",
            timeout_seconds=timeout_seconds,
            tools="",
        )
        require_exact_id_coverage(
            range(1, len(chunk) + 1),
            (item.input_id for item in result.parsed.items),
            stage=f"triage chunk {i}",
        )
        apply_scores(chunk, result.parsed)
        provider_used = result.provider_used

    if any(c.score is None or c.story_key is None or c.novelty is None for c in candidates):
        raise AgentCallError("triage left candidates unscored after coverage validation")
    return provider_used
