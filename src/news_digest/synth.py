"""Summarisation: chunks of SYNTH_CHUNK retrieved stories per agent call.

Each item is one story: the primary article body, sibling outlets'
headlines/snippets as corroboration, and — for updates — the prior gist the
reader was already sent, so bullets carry only the delta (plan §4.6). The
returned `gist` (story-so-far, ≤30 words) feeds the registry, closing the
repeat-detection loop for the next fire.

Every full story must receive a validated summary with exact input-ID
coverage. Any failed or incomplete chunk aborts the fire before email and
archive writes.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from .config import BODY_CHARS_PER_ARTICLE, SYNTH_CHUNK
from .id_coverage import require_exact_id_coverage
from .ports import ModelClient
from .ports import ModelError as AgentCallError
from .schemas import Retrieved, SynthOutput

logger = logging.getLogger("news_digest.synth")

_PROMPT_PATH = Path(__file__).resolve().parent.parent.parent / "prompts" / "summarise.md"
_PACKAGE_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "summarise.md"


def load_prompt() -> str:
    path = _PACKAGE_PROMPT_PATH if _PACKAGE_PROMPT_PATH.is_file() else _PROMPT_PATH
    return path.read_text(encoding="utf-8")


def _item(input_id: int, r: Retrieved) -> dict:
    item: dict = {
        "input_id": input_id,
        "source_url": r.candidate.url,
        "issuer": r.candidate.issuer,
        "provider": r.candidate.provider,
        "headline": r.candidate.headline,
        "published": (r.candidate.published.isoformat() if r.candidate.published else None),
        "body_markdown": r.body_markdown[:BODY_CHARS_PER_ARTICLE],
    }
    if r.candidate.score is not None:
        item["score"] = r.candidate.score
    if r.siblings:
        item["also_reported_by"] = [
            {
                "provider": s.provider,
                "headline": s.headline,
                "snippet": (s.snippet or "")[:500],
            }
            for s in r.siblings
        ]
    if r.novelty == "update" and r.prior_gist:
        item["prior_gist"] = r.prior_gist
    return item


def _chunk_payload(chunk: list[Retrieved]) -> str:
    return json.dumps(
        {"articles": [_item(input_id, r) for input_id, r in enumerate(chunk, start=1)]},
        indent=2,
        ensure_ascii=False,
    )


def apply_summaries(chunk: list[Retrieved], output: SynthOutput) -> None:
    by_id = {input_id: r for input_id, r in enumerate(chunk, start=1)}
    for item in output.summaries:
        r = by_id.get(item.input_id)
        if r is None:
            logger.warning(
                "synth.unknown_input_id",
                extra={"extras": {"input_id": item.input_id}},
            )
            continue
        r.bullets = list(item.bullets)
        r.relevance = item.relevance
        # stripped: the gist is the story's registry identity, and a
        # whitespace-only value would pass the truthiness completeness check
        r.gist = item.gist.strip()


async def run(
    retrieved_full: list[Retrieved],
    *,
    model: ModelClient,
    run_id: str,
    timeout_seconds: int,
) -> str:
    """Summarise every `full` article or raise before the email is rendered."""
    system_prompt = load_prompt()
    starts = range(0, len(retrieved_full), SYNTH_CHUNK)
    pending = iter(starts)
    providers = ["none"] * len(starts)

    async def worker() -> None:
        # Workers share the iterator on one event loop; no task per queued chunk.
        for i in pending:
            chunk = retrieved_full[i : i + SYNTH_CHUNK]
            result = await model.call_json(
                user_prompt=_chunk_payload(chunk),
                system_prompt=system_prompt,
                model_cls=SynthOutput,
                run_id=f"{run_id}-synth-{i // SYNTH_CHUNK}",
                timeout_seconds=timeout_seconds,
                tools="",
            )
            require_exact_id_coverage(
                range(1, len(chunk) + 1),
                (item.input_id for item in result.parsed.summaries),
                stage=f"synth chunk {i // SYNTH_CHUNK}",
            )
            apply_summaries(chunk, result.parsed)
            providers[i // SYNTH_CHUNK] = result.provider_used

    workers = [asyncio.create_task(worker()) for _ in range(min(2, len(starts)))]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        # call_json cancellation terminates its agent subprocess. Drain workers
        # before propagating the original failure (including caller cancellation).
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise

    if any(not r.bullets or not r.relevance or not r.gist for r in retrieved_full):
        raise AgentCallError("synthesis left full articles incomplete after coverage validation")
    return providers[-1] if providers else "none"
