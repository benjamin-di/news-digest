import re
from datetime import timedelta
from types import SimpleNamespace

import frontmatter
import pytest
from scenario import NOW, Articles, Model, Targets, history

from news_digest import archive, registry, selection
from news_digest.config import CLUSTER_GET_ATTEMPTS
from news_digest.engine import prepare
from news_digest.ports import ArticleError, ModelError, ModelResult, Target
from news_digest.runner import MarkdownStore, SlotAlreadyAttempted, WriterBusy, run_once
from news_digest.schemas import SessionHealthSummary, SourceState


class Sink:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    async def send(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return "synthetic-message"


def args(tmp_path, sink=None):
    return dict(
        targets=Targets(),
        articles=Articles(),
        model=Model(),
        sink=sink or Sink(),
        store=MarkdownStore(tmp_path, "reader"),
        slot_key="2026-11-01-PM",
        now=NOW,
        label="PM",
        run_id="fixture",
    )


async def test_prepare_captured_editorial_flow_is_read_only(tmp_path):
    history(tmp_path, archive)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    result = await prepare(
        Targets().load(),
        articles=Articles(),
        model=Model(),
        history_dir=tmp_path,
        now=NOW,
        label="PM",
        run_id="fixture",
    )
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert result.metadata["emitted_urls"] == [
        "https://example.com/new",
        "https://example.com/sibling",
        "https://example.com/update",
    ]
    assert set(result.metadata["filtered_urls"]) == {
        "https://example.com/repeat",
        "https://example.com/routine",
        "https://example.com/stale",
    }
    assert result.metadata["deferred_urls"] == ["https://example.com/defer"]
    assert result.metadata["n_selected"] == 2
    assert result.metadata["n_summarised"] == 2  # provider FULL, even a short article
    assert result.metadata["n_repeats"] == 1
    assert "*(update)*" in result.markdown
    assert result.subject and result.html


async def test_seed_records_without_model_or_delivery(tmp_path):
    kw = args(tmp_path)

    class NoModel:
        async def call_json(self, **_):
            raise AssertionError("seeding called a model")

    kw["model"] = NoModel()
    path = await run_once(**kw)
    assert frontmatter.load(path)["seed"] is True
    assert kw["sink"].calls == []
    assert len(selection.load_seen_urls(kw["store"].directory, now=NOW)) == 7
    with pytest.raises(SlotAlreadyAttempted):
        await run_once(**kw)


@pytest.mark.parametrize("error", [RuntimeError("unknown send"), SystemExit("interrupt")])
async def test_uncertain_effect_reserves_stories_and_slot(tmp_path, error):
    kw = args(tmp_path, Sink(error))
    history(kw["store"].directory, archive)
    with pytest.raises(type(error)):
        await run_once(**kw)
    path = kw["store"].directory / archive.filename_for(NOW, "PM")
    assert frontmatter.load(path)["delivery"] == "attempting"
    with pytest.raises(SlotAlreadyAttempted):
        await run_once(**kw)
    assert len(kw["sink"].calls) == 1
    assert "https://example.com/new" in selection.load_seen_urls(kw["store"].directory, now=NOW)
    assert "https://example.com/defer" not in selection.load_seen_urls(
        kw["store"].directory, now=NOW
    )
    assert {r.key for r in registry.load(kw["store"].directory, now=NOW)["Example Corp"]} >= {
        "new",
        "update",
    }


async def test_success_then_export_failure_never_resends(tmp_path):
    kw = args(tmp_path)
    history(kw["store"].directory, archive)

    def fail(_):
        raise OSError("export unavailable")

    with pytest.raises(OSError):
        await run_once(**kw, exporter=SimpleNamespace(export=fail))
    path = kw["store"].directory / archive.filename_for(NOW, "PM")
    assert frontmatter.load(path)["delivery"] == "sent"
    with pytest.raises(SlotAlreadyAttempted):
        await run_once(**kw)
    assert len(kw["sink"].calls) == 1


async def test_delivery_keys_are_stable_distinct_and_transport_safe(tmp_path):
    identities = [
        ("reader", "2026-11-01-PM"),
        ("reader-one", "2026-11-01-PM"),
        ("reader", "one-2026-11-01-PM"),
        ("reader", "one:2026-11-01-PM"),
        ("r" * 80, "世界: " * 50),
    ]
    keys = []
    for index, (person, slot) in enumerate(identities):
        repeats = []
        for attempt in range(2):
            kw = args(tmp_path / str(index) / str(attempt))
            kw.update(
                store=MarkdownStore(tmp_path / str(index) / str(attempt), person), slot_key=slot
            )
            history(kw["store"].directory, archive)
            path = kw["store"].directory / archive.filename_for(NOW, "PM")

            async def observe(**kwargs):
                intent = frontmatter.load(path)
                assert intent["delivery"] == "attempting"
                assert intent["delivery_key"] == kwargs["delivery_key"]
                assert intent["person"] == person and intent["slot_key"] == slot
                assert re.fullmatch(r"[A-Za-z0-9_-]{1,128}", kwargs["delivery_key"])
                repeats.append(kwargs["delivery_key"])
                return "synthetic-message"

            kw["sink"] = SimpleNamespace(send=observe)
            await run_once(**kw)
            final = frontmatter.load(path)
            assert final["delivery"] == "sent"
            assert final["delivery_key"] == repeats[-1]
        assert repeats[0] == repeats[1]
        keys.append(repeats[0])
    assert len(set(keys)) == len(identities)


async def test_final_write_failure_leaves_attempting(tmp_path, monkeypatch):
    kw = args(tmp_path)
    history(kw["store"].directory, archive)
    original = archive.write

    def fail_final(directory, filename, metadata, body):
        if metadata.get("delivery") == "sent":
            raise OSError("disk failed")
        return original(directory, filename, metadata, body)

    monkeypatch.setattr(archive, "write", fail_final)
    with pytest.raises(OSError):
        await run_once(**kw)
    path = kw["store"].directory / archive.filename_for(NOW, "PM")
    assert frontmatter.load(path)["delivery"] == "attempting"
    with pytest.raises(SlotAlreadyAttempted):
        await run_once(**kw)
    assert len(kw["sink"].calls) == 1


async def test_bad_model_coverage_has_no_effects(tmp_path):
    kw = args(tmp_path)
    history(kw["store"].directory, archive)
    before = sorted(p.name for p in kw["store"].directory.glob("*.md"))

    async def incomplete(**kwargs):
        return SimpleNamespace(parsed=kwargs["model_cls"](items=[]), provider_used="fixture")

    kw["model"] = SimpleNamespace(call_json=incomplete)
    with pytest.raises(ModelError, match="coverage"):
        await run_once(**kw)
    assert sorted(p.name for p in kw["store"].directory.glob("*.md")) == before
    assert not kw["sink"].calls


def test_person_state_and_writer_isolation(tmp_path):
    first = MarkdownStore(tmp_path, "first")
    second = MarkdownStore(tmp_path, "second")
    history(first.directory, archive)
    assert selection.load_seen_urls(second.directory, now=NOW) == set()
    with first.writer():
        with pytest.raises(WriterBusy), MarkdownStore(tmp_path, "first").writer():
            pass
        with second.writer():
            pass
    with pytest.raises(ValueError):
        MarkdownStore(tmp_path, "../escape")


async def test_completed_slot_blocked_even_after_clock_advances(tmp_path):
    kw = args(tmp_path)
    history(kw["store"].directory, archive)
    await run_once(**kw)
    kw["now"] = NOW + timedelta(days=2)
    with pytest.raises(SlotAlreadyAttempted):
        await run_once(**kw)


@pytest.mark.parametrize(
    "opening_error",
    [
        ArticleError("terminal failure", category="operator_action", retryable=False),
        ArticleError("transient failure", category="transport", retryable=True),
    ],
)
async def test_deferred_cluster_rotates_failed_opening_members_across_fires(
    tmp_path, opening_error
):
    """Deferred cluster retry must try untried healthy siblings on the next fire
    instead of re-slicing the same failing opening members forever."""
    urls = [f"https://example.com/story-{i}" for i in range(CLUSTER_GET_ATTEMPTS + 2)]
    failing = set(urls[:CLUSTER_GET_ATTEMPTS])
    healthy_url = urls[CLUSTER_GET_ATTEMPTS]
    get_calls: list[str] = []

    class RotatingArticles:
        async def session_status(self, provider):
            return SessionHealthSummary(provider, "verified")

        async def search(self, query):
            rows = [
                dict(
                    provider="reuters",
                    url=u,
                    headline=f"Major deal {idx}",
                    snippet="Material coverage",
                    published=NOW - timedelta(hours=idx + 1),
                )
                for idx, u in enumerate(urls)
            ]
            return rows, [SourceState("reuters", "ok")]

        async def get(self, url):
            get_calls.append(url)
            if url in failing:
                raise opening_error
            return dict(
                body_markdown="Full verified article body. " * 20,
                word_count=80,
                published=NOW.isoformat(),
            )

    class SingleStoryModel:
        async def call_json(self, **kwargs):
            import json

            payload = json.loads(kwargs["user_prompt"])
            if "issuers" in payload:
                items = [
                    dict(
                        input_id=c["input_id"],
                        score=5,
                        reason="material event",
                        story_key="major-deal",
                        novelty="new",
                    )
                    for group in payload["issuers"]
                    for c in group["candidates"]
                ]
                return ModelResult(kwargs["model_cls"].model_validate(dict(items=items)), "fixture")
            summaries = [
                dict(
                    input_id=a["input_id"],
                    bullets=["Material development confirmed."],
                    relevance="Directly affects the issuer.",
                    gist="Major deal announced.",
                )
                for a in payload["articles"]
            ]
            return ModelResult(
                kwargs["model_cls"].model_validate(dict(summaries=summaries)), "fixture"
            )

    store = MarkdownStore(tmp_path, "reader")
    history(store.directory, archive)
    sink = Sink()
    articles = RotatingArticles()
    model = SingleStoryModel()

    # Fire 1: opening CLUSTER_GET_ATTEMPTS members fail -> whole cluster defers.
    first_path = await run_once(
        targets=Targets(),
        articles=articles,
        model=model,
        sink=sink,
        store=store,
        slot_key="2026-11-01-AM",
        now=NOW,
        label="AM",
        run_id="fire-1",
    )
    assert first_path is not None
    assert sink.calls == []
    assert get_calls == urls[:CLUSTER_GET_ATTEMPTS]

    # Fire 2: must rotate past previously failed opening members and retrieve healthy_url.
    get_calls.clear()
    second_path = await run_once(
        targets=Targets(),
        articles=articles,
        model=model,
        sink=sink,
        store=store,
        slot_key="2026-11-01-PM",
        now=NOW + timedelta(hours=6),
        label="PM",
        run_id="fire-2",
    )
    assert second_path is not None
    assert get_calls == [healthy_url]
    assert len(sink.calls) == 1
    second_post = frontmatter.load(second_path)
    assert set(second_post["emitted_urls"]) == set(urls)
    assert second_post["deferred_urls"] == []


@pytest.mark.parametrize("mode", ["search_exception", "provider_error"])
async def test_seed_fails_when_discovery_has_source_issues_and_zero_candidates(tmp_path, mode):
    """Complete discovery failure on first run must raise instead of writing an empty seed."""

    class FailingArticles:
        async def session_status(self, provider):
            return SessionHealthSummary(provider, "verified")

        async def search(self, query):
            if mode == "search_exception":
                raise RuntimeError("newsclip unreachable")
            return [], [SourceState("reuters", "error", "upstream 503")]

        async def get(self, url):
            raise AssertionError("get should not be called")

    store = MarkdownStore(tmp_path, "reader")
    sink = Sink()
    with pytest.raises(ArticleError):
        await run_once(
            targets=Targets(),
            articles=FailingArticles(),
            model=Model(),
            sink=sink,
            store=store,
            slot_key="2026-11-01-AM",
            now=NOW,
            label="AM",
            run_id="seed-fail",
        )
    assert list(store.directory.glob("*.md")) == []
    assert sink.calls == []


@pytest.mark.parametrize("mode", ["search_exception", "provider_error", "seen_only_with_error"])
async def test_normal_run_fails_when_discovery_has_source_issues_and_zero_candidates(
    tmp_path, mode
):
    """Discovery failure with zero new candidates must raise instead of returning None."""
    history(tmp_path, archive)

    class FailingArticles:
        async def session_status(self, provider):
            return SessionHealthSummary(provider, "verified")

        async def search(self, query):
            if mode == "search_exception":
                raise RuntimeError("newsclip unreachable")
            if mode == "seen_only_with_error":
                return (
                    [
                        dict(
                            provider="cnbc",
                            url="https://example.com/old",
                            headline="Already seen",
                            snippet=None,
                            published=NOW,
                        )
                    ],
                    [SourceState("reuters", "error", "upstream 503")],
                )
            return [], [SourceState("reuters", "error", "upstream 503")]

        async def get(self, url):
            raise AssertionError("get should not be called")

    with pytest.raises(ArticleError):
        await prepare(
            Targets().load(),
            articles=FailingArticles(),
            model=Model(),
            history_dir=tmp_path,
            now=NOW,
            label="PM",
            run_id="normal-fail",
        )


async def test_healthy_zero_candidates_returns_none_and_partial_issues_still_emit(tmp_path):
    """Healthy empty discovery returns None; partial source issues with candidates still render."""
    history(tmp_path, archive)

    class EmptyHealthyArticles:
        async def session_status(self, provider):
            return SessionHealthSummary(provider, "verified")

        async def search(self, query):
            return [], [SourceState("reuters", "ok")]

        async def get(self, url):
            raise AssertionError("get should not be called")

    assert (
        await prepare(
            Targets().load(),
            articles=EmptyHealthyArticles(),
            model=Model(),
            history_dir=tmp_path,
            now=NOW,
            label="PM",
            run_id="healthy-empty",
        )
        is None
    )

    class PartialFailureArticles(Articles):
        async def search(self, query):
            if query == "Failing Corp":
                raise RuntimeError("issuer search failed")
            return await super().search(query)

    result = await prepare(
        [
            Target("Example Corp", ("Example Corp",), "example-corp"),
            Target("Failing Corp", ("Failing Corp",), "failing-corp"),
        ],
        articles=PartialFailureArticles(),
        model=Model(),
        history_dir=tmp_path,
        now=NOW,
        label="PM",
        run_id="partial-ok",
    )
    assert result is not None
    assert "Provider search issues:" in result.markdown
