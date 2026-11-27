"""synth: summary application + payload truncation."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from news_digest import synth
from news_digest.config import BODY_CHARS_PER_ARTICLE, SYNTH_CHUNK
from news_digest.ports import ModelError as AgentCallError
from news_digest.schemas import Candidate, Retrieved, SynthOutput

REUTERS_DISCOVERY_URL = "https://example.com/business/example-issuer-reports-earnings-2026-07-31"


def _retrieved(url: str, body: str = "words " * 300, **story) -> Retrieved:
    return Retrieved(
        candidate=Candidate(
            issuer="Acme",
            provider="ft",
            url=url,
            headline=f"h {url}",
            snippet=None,
            published=None,
        ),
        disposition="full",
        body_markdown=body,
        word_count=300,
        **story,  # siblings / novelty / prior_gist / story_key
    )


def test_apply_summaries_by_input_id_when_output_is_reordered():
    chunk = [_retrieved("https://x.example.com/1"), _retrieved("https://x.example.com/2")]
    out = SynthOutput.model_validate(
        {
            "summaries": [
                {
                    "input_id": 2,
                    "bullets": ["second article"],
                    "relevance": "second relevance",
                    "gist": "second gist",
                },
                {
                    "input_id": 1,
                    "bullets": ["first article"],
                    "relevance": "first relevance",
                    "gist": "first gist",
                },
            ]
        }
    )
    synth.apply_summaries(chunk, out)
    assert chunk[0].bullets == ["first article"]
    assert chunk[0].relevance == "first relevance"
    assert chunk[1].bullets == ["second article"]
    assert chunk[1].relevance == "second relevance"


def test_apply_summaries_ignores_unknown_input_id():
    chunk = [_retrieved("https://x.example.com/1")]
    out = SynthOutput.model_validate(
        {
            "summaries": [
                {
                    "input_id": 2,
                    "bullets": ["b"],
                    "relevance": "r",
                    "gist": "g",
                }
            ]
        }
    )
    synth.apply_summaries(chunk, out)
    assert chunk[0].bullets == []  # renders headline+link downstream


async def test_run_rejects_incomplete_input_id_coverage(monkeypatch, tmp_path):
    async def incomplete_call(**_kwargs):
        return SimpleNamespace(
            parsed=SynthOutput(summaries=[]),
            provider_used="claude",
        )

    model = SimpleNamespace(call_json=incomplete_call)
    with pytest.raises(AgentCallError, match="input ID coverage mismatch"):
        await synth.run(
            [_retrieved("https://x.example.com/missing")],
            model=model,
            run_id="test",
            timeout_seconds=10,
        )


async def test_run_propagates_agent_failure(monkeypatch, tmp_path):
    async def failed_call(**_kwargs):
        raise AgentCallError("auth failure", auth_failure=True)

    model = SimpleNamespace(call_json=failed_call)
    with pytest.raises(AgentCallError, match="auth failure"):
        await synth.run(
            [_retrieved("https://x.example.com/1")],
            model=model,
            run_id="test",
            timeout_seconds=10,
        )


def test_payload_truncates_body():
    r = _retrieved("https://x.example.com/1", body="x" * (BODY_CHARS_PER_ARTICLE + 5000))
    payload = json.loads(synth._chunk_payload([r]))
    assert len(payload["articles"][0]["body_markdown"]) == BODY_CHARS_PER_ARTICLE
    assert payload["articles"][0]["input_id"] == 1
    assert payload["articles"][0]["source_url"] == "https://x.example.com/1"
    # single-outlet story with no prior coverage: no optional keys at all
    assert "also_reported_by" not in payload["articles"][0]
    assert "prior_gist" not in payload["articles"][0]


def test_payload_carries_siblings_and_update_gist():
    sibling = Candidate(
        issuer="Acme",
        provider="cnbc",
        url="https://x.example.com/sib",
        headline="sibling headline",
        snippet="s" * 600,
        published=None,
    )
    update = _retrieved(
        "https://x.example.com/1",
        siblings=[sibling],
        novelty="update",
        prior_gist="what the reader already knows",
    )
    fresh_with_sibling = _retrieved(
        "https://x.example.com/2",
        siblings=[sibling],
        novelty="new",
        prior_gist="must not leak for non-updates",
    )
    payload = json.loads(synth._chunk_payload([update, fresh_with_sibling]))
    first, second = payload["articles"]
    assert first["also_reported_by"] == [
        {
            "provider": "cnbc",
            "headline": "sibling headline",
            "snippet": "s" * 500,  # bounded like candidate snippets
        }
    ]
    assert first["prior_gist"] == "what the reader already knows"
    assert "prior_gist" not in second  # gist rides only on updates


async def test_run_fails_closed_when_gist_missing(monkeypatch, tmp_path):
    """Exact coverage with an empty-ish gist must still abort the fire."""
    retrieved = _retrieved("https://x.example.com/1")

    async def sneaky_call(**_kwargs):
        out = SynthOutput.model_validate(
            {
                "summaries": [
                    {
                        "input_id": 1,
                        "bullets": ["b"],
                        "relevance": "r",
                        "gist": "g",
                    }
                ]
            }
        )
        out.summaries[0].gist = ""  # bypass pydantic to hit the run() check
        return SimpleNamespace(parsed=out, provider_used="claude")

    model = SimpleNamespace(call_json=sneaky_call)
    with pytest.raises(AgentCallError, match="incomplete"):
        await synth.run(
            [retrieved],
            model=model,
            run_id="test",
            timeout_seconds=10,
        )


async def test_run_preserves_reuters_source_url(monkeypatch, tmp_path):
    retrieved = _retrieved(REUTERS_DISCOVERY_URL)

    async def valid_call(**kwargs):
        payload = json.loads(kwargs["user_prompt"])
        assert payload["articles"][0]["input_id"] == 1
        assert payload["articles"][0]["source_url"] == REUTERS_DISCOVERY_URL
        return SimpleNamespace(
            parsed=SynthOutput.model_validate(
                {
                    "summaries": [
                        {
                            "input_id": 1,
                            "bullets": ["fact"],
                            "relevance": "relevance",
                            "gist": "gist so far",
                        }
                    ]
                }
            ),
            provider_used="claude",
        )

    model = SimpleNamespace(call_json=valid_call)
    await synth.run(
        [retrieved],
        model=model,
        run_id="test",
        timeout_seconds=10,
    )

    assert retrieved.candidate.url == REUTERS_DISCOVERY_URL
    assert retrieved.bullets == ["fact"]
    assert retrieved.gist == "gist so far"


def test_prompt_loads():
    text = synth.load_prompt()
    assert '"summaries"' in text and "input_id" in text
    assert "prior_gist" in text and "also_reported_by" in text


async def test_run_bounds_concurrency_and_maps_out_of_order_chunks(monkeypatch, tmp_path):
    articles = [_retrieved(f"https://x.example.com/{i}") for i in range(SYNTH_CHUNK * 2 + 1)]
    last_started = asyncio.Event()
    active = peak = 0
    run_ids = []

    async def valid_call(**kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        run_ids.append(kwargs["run_id"])
        index = int(kwargs["run_id"].rsplit("-", 1)[1])
        try:
            if index == 0:
                await last_started.wait()
            elif index == 2:
                last_started.set()
            await asyncio.sleep(0)
            payload = json.loads(kwargs["user_prompt"])["articles"]
            return SimpleNamespace(
                parsed=SynthOutput.model_validate(
                    {
                        "summaries": [
                            {
                                "input_id": item["input_id"],
                                "bullets": [item["source_url"]],
                                "relevance": "r",
                                "gist": item["source_url"],
                            }
                            for item in reversed(payload)
                        ]
                    }
                ),
                provider_used=f"provider-{index}",
            )
        finally:
            active -= 1

    model = SimpleNamespace(call_json=valid_call)
    provider = await asyncio.wait_for(
        synth.run(
            articles,
            model=model,
            run_id="test",
            timeout_seconds=10,
        ),
        timeout=5,
    )
    assert peak == 2 and active == 0
    assert run_ids == ["test-synth-0", "test-synth-1", "test-synth-2"]
    assert provider == "provider-2"  # Last logical chunk, not last to finish.
    assert [r.bullets for r in articles] == [[r.candidate.url] for r in articles]
    assert [r.gist for r in articles] == [r.candidate.url for r in articles]


@pytest.mark.parametrize("cancel_caller", [False, True])
async def test_run_cancels_and_drains_workers_on_failure_or_cancellation(
    monkeypatch,
    tmp_path,
    cancel_caller,
):
    second_started = asyncio.Event()
    started = []
    drained = []

    async def blocked_call(**kwargs):
        index = int(kwargs["run_id"].rsplit("-", 1)[1])
        started.append(index)
        try:
            if index == 1:
                second_started.set()
            await second_started.wait()
            if index == 0 and not cancel_caller:
                raise AgentCallError("chunk failed", auth_failure=True)
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            drained.append(index)

    model = SimpleNamespace(call_json=blocked_call)
    task = asyncio.create_task(
        synth.run(
            [_retrieved(f"https://x.example.com/{i}") for i in range(SYNTH_CHUNK * 3)],
            model=model,
            run_id="test",
            timeout_seconds=10,
        )
    )
    try:
        await asyncio.wait_for(second_started.wait(), timeout=5)
        if cancel_caller:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(AgentCallError, match="chunk failed") as exc:
                await asyncio.wait_for(task, timeout=5)
            assert exc.value.auth_failure
        assert started == [0, 1]  # Queued third chunk was never launched.
        assert sorted(drained) == [0, 1]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
