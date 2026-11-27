"""_retrieve: cluster-wise cap, skip-list, member fallback, and date floor."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from news_digest.config import CLUSTER_GET_ATTEMPTS
from news_digest.engine import _retrieve
from news_digest.ports import ArticleError as NewsclipToolError
from news_digest.schemas import Candidate, Cluster, StoryRecord

NOW = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)


def _cand(url: str, provider: str = "cnbc") -> Candidate:
    c = Candidate(
        issuer="Acme",
        provider=provider,
        url=url,
        headline=f"h {url}",
        snippet=None,
        published=NOW - timedelta(hours=4),
        story_key="some-story",
        novelty="new",
    )
    c.score = 4
    return c


def _cluster(
    *members: Candidate,
    story_key: str = "some-story",
    novelty: str = "new",
    prior: StoryRecord | None = None,
) -> Cluster:
    return Cluster(
        issuer="Acme",
        story_key=story_key,
        novelty=novelty,
        members=list(members),
        prior=prior,
    )


class FakeClient:
    """Programmable stand-in for NewsclipClient.get."""

    def __init__(self, responses: dict[str, dict | Exception]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def get(self, url: str) -> dict:
        self.calls.append(url)
        r = self.responses[url]
        if isinstance(r, Exception):
            raise r
        return r


def _article(words: int, published: datetime | None = None) -> dict:
    return {
        "word_count": words,
        "body_markdown": "w " * words,
        "published": published.isoformat() if published else None,
    }


_RETRYABLE = NewsclipToolError(
    "newsclip tool error (transport): provider transport failed",
    category="transport",
    retryable=True,
    action="retry_later",
)
_RENEWAL_PENDING = NewsclipToolError(
    "newsclip tool error (content_not_full): full content unavailable",
    category="content_not_full",
    retryable=False,
    action="renewal_pending",
)
_TERMINAL = NewsclipToolError(
    "newsclip tool error (operator_action): operator action required",
    category="operator_action",
    retryable=False,
    action="human_account_check",
)


async def test_verified_short_article_and_failure_dispositions():
    client = FakeClient(
        {
            "https://x.example.com/full": _article(400, NOW - timedelta(hours=2)),
            "https://x.example.com/short": _article(225, NOW - timedelta(hours=2)),
            "https://x.example.com/broken": RuntimeError("challenge"),
        }
    )
    emitted, stale, deferred = await _retrieve(
        client,
        [
            _cluster(_cand("https://x.example.com/full"), story_key="story-a"),
            _cluster(_cand("https://x.example.com/short"), story_key="story-b"),
            _cluster(_cand("https://x.example.com/broken"), story_key="story-c"),
        ],
        skiplist=[],
        max_stories=20,
        now=NOW,
    )
    by_url = {r.candidate.url: r for r in emitted}
    assert by_url["https://x.example.com/full"].disposition == "full"
    assert by_url["https://x.example.com/short"].disposition == "full"
    assert by_url["https://x.example.com/short"].word_count == 225
    # single-member cluster, terminal failure -> headline+link, never dropped
    assert by_url["https://x.example.com/broken"].disposition == "unretrieved"
    assert not stale and not deferred


async def test_story_fields_flow_onto_retrieved():
    prior = StoryRecord(
        key="story-a",
        issuer="Acme",
        gist="what the reader knows",
        headline="h",
        urls=(),
        published=None,
        emitted_at=NOW - timedelta(days=1),
    )
    client = FakeClient({"https://x.example.com/full": _article(400)})
    emitted, _, _ = await _retrieve(
        client,
        [
            _cluster(
                _cand("https://x.example.com/full"),
                _cand("https://x.example.com/sib", "ft"),
                story_key="story-a",
                novelty="update",
                prior=prior,
            )
        ],
        skiplist=["ft"],
        max_stories=20,
        now=NOW,
    )
    (r,) = emitted
    assert r.story_key == "story-a"
    assert r.novelty == "update"
    assert r.prior_gist == "what the reader knows"
    assert [s.url for s in r.siblings] == ["https://x.example.com/sib"]


async def test_retryable_failure_defers_whole_cluster_unseen():
    a, b = _cand("https://x.example.com/retry"), _cand("https://x.example.com/never-tried", "ft")
    client = FakeClient({a.url: _RETRYABLE})
    emitted, stale, deferred = await _retrieve(
        client,
        [_cluster(a, b)],
        skiplist=["ft"],
        max_stories=20,
        now=NOW,
    )
    assert emitted == [] and stale == []
    assert len(deferred) == 1
    assert [m.url for m in deferred[0].members] == [a.url, b.url]
    assert a.reason == "retryable retrieval failure (transport)"
    assert deferred[0].reason == ("recoverable retrieval failures; session-unavailable members")


async def test_renewal_pending_defers_cluster():
    cand = _cand("https://x.example.com/renew")
    client = FakeClient({cand.url: _RENEWAL_PENDING})
    emitted, stale, deferred = await _retrieve(
        client,
        [_cluster(cand)],
        skiplist=[],
        max_stories=20,
        now=NOW,
    )
    assert emitted == [] and stale == []
    assert len(deferred) == 1
    assert cand.reason == ("renewal-pending retrieval failure (content_not_full)")


async def test_terminal_failure_falls_back_to_sibling_url():
    """The concrete win over per-article retrieval: another outlet's copy of
    the same story is fetched instead of rendering headline-only."""
    a = _cand("https://x.example.com/wsj-dead", "wsj")
    b = _cand("https://x.example.com/cnbc-alive", "cnbc")
    client = FakeClient(
        {
            a.url: _TERMINAL,
            b.url: _article(400, NOW - timedelta(hours=2)),
        }
    )
    emitted, stale, deferred = await _retrieve(
        client,
        [_cluster(a, b)],
        skiplist=[],
        max_stories=20,
        now=NOW,
    )
    assert client.calls == [a.url, b.url]
    (r,) = emitted
    assert r.disposition == "full"
    assert r.candidate.url == b.url
    assert [s.url for s in r.siblings] == [a.url]  # dead member still linked
    assert not stale and not deferred


async def test_all_terminal_emits_unretrieved_once():
    a = _cand("https://x.example.com/dead1"), _cand("https://x.example.com/dead2")
    client = FakeClient({c.url: _TERMINAL for c in a})
    emitted, stale, deferred = await _retrieve(
        client,
        [_cluster(*a)],
        skiplist=[],
        max_stories=20,
        now=NOW,
    )
    (r,) = emitted
    assert r.disposition == "unretrieved"
    assert r.candidate.url == a[0].url
    assert [s.url for s in r.siblings] == [a[1].url]
    assert r.error and "operator_action" in r.error
    assert not stale and not deferred


async def test_mixed_terminal_and_recoverable_defers():
    """A terminal member plus a retryable member: the story was not told and
    something recoverable remains -> the whole cluster stays unseen."""
    a, b = _cand("https://x.example.com/dead"), _cand("https://x.example.com/retry")
    client = FakeClient({a.url: _TERMINAL, b.url: _RETRYABLE})
    emitted, stale, deferred = await _retrieve(
        client,
        [_cluster(a, b)],
        skiplist=[],
        max_stories=20,
        now=NOW,
    )
    assert emitted == [] and stale == []
    assert len(deferred) == 1


async def test_attempts_bound_defers_rather_than_burning_deadline():
    members = [_cand(f"https://x.example.com/dead{i}") for i in range(CLUSTER_GET_ATTEMPTS + 2)]
    client = FakeClient({m.url: _TERMINAL for m in members})
    emitted, _, deferred = await _retrieve(
        client,
        [_cluster(*members)],
        skiplist=[],
        max_stories=20,
        now=NOW,
    )
    assert len(client.calls) == CLUSTER_GET_ATTEMPTS
    # untried members remain -> defer, do not emit headline-only yet
    assert emitted == []
    assert len(deferred) == 1


async def test_all_members_skiplisted_defers_whole_cluster():
    a = _cand("https://x.example.com/ft1", "ft")
    b = _cand("https://x.example.com/ft2", "ft")
    client = FakeClient({})
    emitted, _, deferred = await _retrieve(
        client,
        [_cluster(a, b)],
        skiplist=["ft"],
        max_stories=20,
        now=NOW,
    )
    assert client.calls == []
    assert emitted == []
    assert len(deferred) == 1
    assert deferred[0].reason == "provider session unavailable (ft)"


async def test_skiplist_costs_no_cap_slot():
    client = FakeClient({"https://x.example.com/c": _article(400)})
    ft_cluster = _cluster(_cand("https://x.example.com/f1", "ft"), story_key="story-a")
    ok_cluster = _cluster(_cand("https://x.example.com/c"), story_key="story-b")
    emitted, _, deferred = await _retrieve(
        client,
        [ft_cluster, ok_cluster],
        skiplist=["ft"],
        max_stories=1,
        now=NOW,
    )
    assert client.calls == ["https://x.example.com/c"]
    assert [r.candidate.url for r in emitted] == ["https://x.example.com/c"]
    assert deferred == [ft_cluster]


async def test_cap_counts_stories_not_member_gets():
    client = FakeClient(
        {
            "https://x.example.com/dead": _TERMINAL,
            "https://x.example.com/alive": _article(400),
            "https://x.example.com/2": _article(400),
            "https://x.example.com/3": _article(400),
        }
    )
    fallback_cluster = _cluster(
        _cand("https://x.example.com/dead"),
        _cand("https://x.example.com/alive"),
        story_key="story-a",
    )
    clusters = [
        fallback_cluster,
        _cluster(_cand("https://x.example.com/2"), story_key="story-b"),
        _cluster(_cand("https://x.example.com/3"), story_key="story-c"),
    ]
    emitted, _, deferred = await _retrieve(
        client,
        clusters,
        skiplist=[],
        max_stories=2,
        now=NOW,
    )
    # story-a consumed ONE slot despite two gets; story-c hit the cap
    assert len(emitted) == 2
    assert [cl.story_key for cl in deferred] == ["story-c"]


async def test_partial_skiplist_with_terminal_attempts_defers():
    """Attempted members all died terminally, but a session-unavailable
    member remains: the story was not told and could still be — defer."""
    dead = _cand("https://x.example.com/dead")
    paid = _cand("https://x.example.com/ft", "ft")
    client = FakeClient({dead.url: _TERMINAL})
    emitted, stale, deferred = await _retrieve(
        client,
        [_cluster(dead, paid)],
        skiplist=["ft"],
        max_stories=20,
        now=NOW,
    )
    assert emitted == [] and stale == []
    assert len(deferred) == 1
    assert deferred[0].reason == "session-unavailable members"


async def test_recoverable_deferral_still_consumes_cap_slot():
    """The cap is a load valve: a story that defers on recoverable failures
    has already spent provider budget and keeps its slot."""
    retry_cluster = _cluster(_cand("https://x.example.com/retry"), story_key="story-a")
    healthy = _cluster(_cand("https://x.example.com/ok"), story_key="story-b")
    client = FakeClient(
        {
            "https://x.example.com/retry": _RETRYABLE,
            "https://x.example.com/ok": _article(400),
        }
    )
    emitted, _, deferred = await _retrieve(
        client,
        [retry_cluster, healthy],
        skiplist=[],
        max_stories=1,
        now=NOW,
    )
    assert emitted == []
    assert {cl.story_key for cl in deferred} == {"story-a", "story-b"}
    assert healthy.reason == "story cap or stage deadline reached"


async def test_naive_retrieved_date_does_not_kill_the_fire():
    """An offset-less ISO date from `get` must compare cleanly against the
    aware floor (naive -> UTC), not TypeError the whole fire."""
    naive_old = (NOW - timedelta(days=30)).replace(tzinfo=None)
    client = FakeClient(
        {
            "https://x.example.com/naive": {
                "word_count": 400,
                "body_markdown": "w " * 400,
                "published": naive_old.isoformat(),  # no timezone suffix
            }
        }
    )
    emitted, stale, deferred = await _retrieve(
        client,
        [_cluster(_cand("https://x.example.com/naive"))],
        skiplist=[],
        max_stories=20,
        now=NOW,
    )
    assert emitted == [] and deferred == []
    assert stale[0].disposition == "stale"


async def test_post_retrieval_floor_stales_whole_cluster():
    """Undated-at-search story whose retrieved date is ancient -> the whole
    cluster is stale-filtered (every member marked seen), never emitted."""
    old = NOW - timedelta(days=30)
    a = _cand("https://x.example.com/old")
    a.published = None
    b = _cand("https://x.example.com/old-sib", "ft")
    client = FakeClient({a.url: _article(400, old)})
    emitted, stale, deferred = await _retrieve(
        client,
        [_cluster(a, b)],
        skiplist=[],
        max_stories=20,
        now=NOW,
    )
    assert emitted == [] and deferred == []
    (r,) = stale
    assert r.disposition == "stale"
    assert a.reason == "stale at retrieval"
    assert b.reason == "stale at retrieval"
    assert [s.url for s in r.siblings] == [b.url]
