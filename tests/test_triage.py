"""triage: scoring, clustering, chunk packing, and fail-closed coverage."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from news_digest import triage
from news_digest.ports import ModelError as AgentCallError
from news_digest.schemas import Candidate, StoryRecord, TriageOutput

NOW = datetime(2026, 7, 29, tzinfo=timezone.utc)


def _cand(
    url: str,
    published: datetime | None = None,
    issuer: str = "Acme",
    score: int | None = None,
    story_key: str | None = None,
    novelty: str | None = None,
) -> Candidate:
    return Candidate(
        issuer=issuer,
        provider="ft",
        url=url,
        headline=f"h {url}",
        snippet=None,
        published=published,
        score=score,
        story_key=story_key,
        novelty=novelty,
    )


def _record(key: str, issuer: str = "Acme", gist: str = "gist") -> StoryRecord:
    return StoryRecord(
        key=key,
        issuer=issuer,
        gist=gist,
        headline="h",
        urls=(),
        published=None,
        emitted_at=NOW - timedelta(days=1),
    )


def test_apply_scores_matches_by_input_id_when_output_is_reordered():
    chunk = [_cand("https://x.example.com/1"), _cand("https://x.example.com/2")]
    out = TriageOutput.model_validate(
        {
            "items": [
                {
                    "input_id": 2,
                    "score": 1,
                    "reason": "listicle",
                    "story_key": "gadget-listicle",
                    "novelty": "new",
                },
                {
                    "input_id": 1,
                    "score": 5,
                    "reason": "earnings",
                    "story_key": "acme-q2-earnings",
                    "novelty": "update",
                },
            ]
        }
    )
    triage.apply_scores(chunk, out)
    assert chunk[0].score == 5 and chunk[1].score == 1
    assert chunk[0].story_key == "acme-q2-earnings"
    assert chunk[0].novelty == "update"
    assert chunk[1].story_key == "gadget-listicle"


def test_apply_scores_ignores_unknown_input_id():
    chunk = [_cand("https://x.example.com/1")]
    out = TriageOutput.model_validate(
        {
            "items": [
                {
                    "input_id": 2,
                    "score": 5,
                    "reason": "x",
                    "story_key": "some-story",
                    "novelty": "new",
                }
            ]
        }
    )
    triage.apply_scores(chunk, out)
    assert chunk[0].score is None


async def test_run_rejects_incomplete_input_id_coverage(monkeypatch, tmp_path):
    async def incomplete_call(**_kwargs):
        return SimpleNamespace(
            parsed=TriageOutput(items=[]),
            provider_used="claude",
        )

    model = SimpleNamespace(call_json=incomplete_call)
    with pytest.raises(AgentCallError, match="input ID coverage mismatch"):
        await triage.run(
            [_cand("https://x.example.com/missing")],
            registry={},
            model=model,
            run_id="test",
            timeout_seconds=10,
        )


async def test_run_propagates_agent_failure(monkeypatch, tmp_path):
    calls = 0

    async def failed_call(**_kwargs):
        nonlocal calls
        calls += 1
        raise AgentCallError("auth failure", auth_failure=True)

    model = SimpleNamespace(call_json=failed_call)
    with pytest.raises(AgentCallError, match="auth failure"):
        await triage.run(
            [_cand(f"https://x.example.com/{i}") for i in range(50)],
            registry={},
            model=model,
            run_id="test",
            timeout_seconds=10,
        )
    assert calls == 1


def test_retrieval_order_score_then_recency():
    a = _cand("https://x.example.com/a", NOW - timedelta(hours=1), score=4)
    b = _cand("https://x.example.com/b", NOW, score=5)
    c = _cand("https://x.example.com/c", NOW, score=4)
    d = _cand("https://x.example.com/d", None, score=4)  # undated sorts last in tier
    out = triage.retrieval_order([a, b, c, d])
    assert [x.url for x in out] == [
        "https://x.example.com/b",
        "https://x.example.com/c",
        "https://x.example.com/a",
        "https://x.example.com/d",
    ]


# ---- chunk packing: an issuer never splits ---------------------------------


def test_pack_chunks_never_splits_an_issuer():
    cands = (
        [_cand(f"https://a.example.com/{i}", issuer="Alpha") for i in range(30)]
        + [_cand(f"https://b.example.com/{i}", issuer="Beta") for i in range(30)]
        + [_cand(f"https://c.example.com/{i}", issuer="Gamma") for i in range(10)]
    )
    chunks = triage.pack_chunks(cands, chunk_size=40)
    for chunk in chunks:
        issuers_here = {c.issuer for c in chunk}
        for issuer in issuers_here:
            total = sum(1 for c in cands if c.issuer == issuer)
            got = sum(1 for c in chunk if c.issuer == issuer)
            assert got == total, f"{issuer} split across chunks"
    assert sum(len(ch) for ch in chunks) == len(cands)


def test_pack_chunks_deterministic_despite_arrival_order():
    a = [_cand(f"https://a.example.com/{i}", issuer="Alpha") for i in range(5)]
    b = [_cand(f"https://b.example.com/{i}", issuer="Beta") for i in range(3)]
    urls_1 = [[c.url for c in ch] for ch in triage.pack_chunks(a + b, chunk_size=6)]
    urls_2 = [[c.url for c in ch] for ch in triage.pack_chunks(b + a, chunk_size=6)]
    assert urls_1 == urls_2


def test_pack_chunks_oversized_issuer_gets_own_chunk():
    big = [_cand(f"https://a.example.com/{i}", issuer="Alpha") for i in range(45)]
    small = [_cand(f"https://b.example.com/{i}", issuer="Beta") for i in range(5)]
    chunks = triage.pack_chunks(big + small, chunk_size=40)
    assert sorted(len(ch) for ch in chunks) == [5, 45]


# ---- payload shape ----------------------------------------------------------


def test_payload_groups_issuers_with_registry_gists():
    registry = {
        "Acme": [_record("acme-factory-financing", gist="Acme finances a fictional $7bn factory.")]
    }
    payload = json.loads(
        triage._chunk_payload(
            [
                _cand("https://x.example.com/1"),
                _cand("https://x.example.com/2", issuer="Example Labs"),
                _cand("https://x.example.com/3"),
            ],
            registry,
        )
    )
    by_issuer = {e["issuer"]: e for e in payload["issuers"]}
    assert set(by_issuer) == {"Acme", "Example Labs"}
    # input_id stays chunk-local and unique ACROSS issuers
    ids = [c["input_id"] for e in payload["issuers"] for c in e["candidates"]]
    assert sorted(ids) == [1, 2, 3]
    assert [c["source_url"] for c in by_issuer["Acme"]["candidates"]] == [
        "https://x.example.com/1",
        "https://x.example.com/3",
    ]
    stories = by_issuer["Acme"]["recent_stories"]
    assert stories[0]["story_key"] == "acme-factory-financing"
    assert stories[0]["gist"] == "Acme finances a fictional $7bn factory."
    assert stories[0]["last_sent"] == "2026-07-28"
    assert by_issuer["Example Labs"]["recent_stories"] == []


# ---- clustering --------------------------------------------------------------


def test_build_clusters_groups_same_story():
    a = _cand(
        "https://x.example.com/a", NOW, score=5, story_key="acme-factory-financing", novelty="new"
    )
    b = _cand(
        "https://x.example.com/b",
        NOW - timedelta(hours=2),
        score=4,
        story_key="acme-factory-financing",
        novelty="new",
    )
    c = _cand(
        "https://x.example.com/c",
        NOW,
        score=3,
        story_key="example-phone-launch",
        novelty="new",
        issuer="Example Labs",
    )
    clusters = triage.build_clusters([a, b, c], registry={})
    assert len(clusters) == 2
    financing = next(cl for cl in clusters if cl.story_key == "acme-factory-financing")
    assert [m.url for m in financing.members] == [
        "https://x.example.com/a",
        "https://x.example.com/b",
    ]
    assert financing.novelty == "new"
    assert financing.prior is None


def test_build_clusters_registry_key_match_coerces_new_to_update():
    prior = _record("acme-factory-financing")
    a = _cand(
        "https://x.example.com/a", NOW, score=5, story_key="acme-factory-financing", novelty="new"
    )
    clusters = triage.build_clusters([a], registry={"Acme": [prior]})
    assert clusters[0].novelty == "update"
    assert clusters[0].prior is prior


def test_build_clusters_update_without_registry_match():
    a = _cand("https://x.example.com/a", NOW, score=5, story_key="drifted-key", novelty="update")
    clusters = triage.build_clusters([a], registry={})
    assert clusters[0].novelty == "update"
    assert clusters[0].prior is None


def test_build_clusters_drops_leaked_repeats():
    """Defense in depth: a repeat that slips past the caller's partition is
    dropped (and logged), never clustered into an emission."""
    leaked = _cand(
        "https://x.example.com/leak", NOW, score=5, story_key="known-story", novelty="repeat"
    )
    fresh = _cand("https://x.example.com/ok", NOW, score=5, story_key="other-story", novelty="new")
    clusters = triage.build_clusters([leaked, fresh], registry={})
    assert [cl.story_key for cl in clusters] == ["other-story"]


async def test_run_multi_chunk_identity_mapping(monkeypatch, tmp_path):
    """pack_chunks reorders candidates across chunks; every candidate must
    still receive the score/key derived from its own payload row."""
    cands = (
        [_cand(f"https://a.example.com/{i}", issuer="Alpha") for i in range(4)]
        + [_cand(f"https://b.example.com/{i}", issuer="Beta") for i in range(3)]
        + [_cand(f"https://c.example.com/{i}", issuer="Gamma") for i in range(3)]
    )
    monkeypatch.setattr(triage, "TRIAGE_CHUNK", 5)

    async def echo_call(**kwargs):
        payload = json.loads(kwargs["user_prompt"])
        items = [
            {
                "input_id": c["input_id"],
                "score": 3,
                "reason": "ok",
                # derive the key from the row itself so a mis-mapped
                # input_id would visibly corrupt a different candidate
                "story_key": c["source_url"]
                .replace("https://", "")
                .replace("/", "-")
                .replace(".", "-"),
                "novelty": "new",
            }
            for block in payload["issuers"]
            for c in block["candidates"]
        ]
        return SimpleNamespace(
            parsed=TriageOutput.model_validate({"items": items}),
            provider_used="claude",
        )

    model = SimpleNamespace(call_json=echo_call)
    await triage.run(
        cands,
        registry={},
        model=model,
        run_id="test",
        timeout_seconds=10,
    )
    for c in cands:
        assert c.story_key == c.url.replace("https://", "").replace("/", "-").replace(".", "-")


def test_cluster_order_score_then_newest_member():
    hot = triage.build_clusters(
        [
            _cand(
                "https://x.example.com/hot",
                NOW - timedelta(hours=6),
                score=5,
                story_key="hot-story",
                novelty="new",
            )
        ],
        registry={},
    )
    fresh = triage.build_clusters(
        [
            _cand(
                "https://x.example.com/f1",
                NOW - timedelta(days=2),
                score=4,
                story_key="fresh-story",
                novelty="new",
            ),
            _cand("https://x.example.com/f2", NOW, score=4, story_key="fresh-story", novelty="new"),
        ],
        registry={},
    )
    stale = triage.build_clusters(
        [_cand("https://x.example.com/s", None, score=4, story_key="undated-story", novelty="new")],
        registry={},
    )
    ordered = triage.cluster_order(stale + fresh + hot)
    assert [cl.story_key for cl in ordered] == [
        "hot-story",
        "fresh-story",
        "undated-story",
    ]


def test_prompt_loads():
    text = triage.load_prompt()
    assert '"items"' in text and "input_id" in text
    assert "story_key" in text and "novelty" in text
