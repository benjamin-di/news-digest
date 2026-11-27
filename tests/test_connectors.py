"""Exercise real HTTP adapters/official SDK through synthetic transports only."""

import asyncio
import json

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from news_digest.newsclip import NewsclipArticles
from news_digest.ports import ArticleError, ModelError
from news_digest.responses import ResponsesModel
from news_digest.settings import (
    LlmSettings,
    NewsclipSettings,
    Settings,
    endpoint_url,
    load,
    read_secret,
)


def secret(tmp_path, name="token"):
    path = tmp_path / name
    path.write_text("synthetic-secret")
    path.chmod(0o600)
    return path


def newsclip(tmp_path, handler, **kwargs):
    return NewsclipArticles(
        NewsclipSettings(
            url="https://example.com/users/reader/", token_file=secret(tmp_path), **kwargs
        ),
        transport=httpx.MockTransport(handler),
    )


async def test_newsclip_authenticated_public_get_accepts_short_full_article(tmp_path):
    async def handle(request):
        assert str(request.url) == "https://example.com/users/reader/api/get"
        assert request.headers["Authorization"] == "Bearer synthetic-secret"
        assert json.loads(request.content) == {"url": "https://example.com/article"}
        # Public Article contains no access_state: successful get is FULL authority.
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "body_markdown": "A short complete article.",
                    "word_count": 5,
                    "published": None,
                    "extraction": {"extractor_name": "fixture"},
                },
            },
        )

    async with newsclip(tmp_path, handle) as client:
        result = await client.get("https://example.com/article")
    assert result["word_count"] == 5
    assert result["body_markdown"] == "A short complete article."


async def test_newsclip_search_and_health_contract(tmp_path):
    def handle(request):
        payload = json.loads(request.content)
        assert "person" not in payload and "account" not in payload
        if request.url.path.endswith("search"):
            assert payload["filters"]["limit"] == 100
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "results": [
                            {
                                "provider": "reuters",
                                "url": "https://example.com/a",
                                "headline": "Synthetic",
                                "published": "2026-11-01T12:00:00Z",
                            }
                        ],
                        "sources": [{"provider": "reuters", "state": "ok"}],
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "provider": "ft",
                    "status": "verified",
                    "health": "stale",
                    "consecutive_renewal_failures": 2,
                    "last_renewal_error": "private raw diagnosis",
                },
            },
        )

    async with newsclip(tmp_path, handle) as client:
        hits, sources = await client.search("Example")
        health = await client.session_status("ft")
    assert hits[0]["url"] == "https://example.com/a"
    assert sources[0].state == "ok"
    assert health.health == "stale" and health.consecutive_renewal_failures == 2
    assert health.last_renewal_error == "renewal failed"


async def test_newsclip_error_fields_preserved_diagnostics_sanitized(tmp_path):
    def handle(request):
        return httpx.Response(
            200,
            json={
                "ok": False,
                "category": "provider_defense",
                "retryable": True,
                "retry_after_seconds": 7.5,
                "action": "retry_later",
                "message": "raw synthetic-secret must never be logged",
            },
        )

    async with newsclip(tmp_path, handle) as client:
        with pytest.raises(ArticleError) as error:
            await client.get("https://example.com/a")
    assert error.value.category == "provider_defense"
    assert error.value.retryable and error.value.retry_after_seconds == 7.5
    assert error.value.action == "retry_later"
    assert "synthetic-secret" not in str(error.value)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "https://elsewhere.example.com/steal"}),
        httpx.Response(401, text="synthetic-secret"),
        httpx.Response(200, json={"ok": True}),
        httpx.Response(200, json={"ok": "true", "result": {}}),
        httpx.Response(200, json={"ok": False, "category": "unknown-private-detail"}),
        httpx.Response(200, json={"ok": False, "category": "transport", "retry_after_seconds": -1}),
        httpx.Response(200, json={"ok": True, "result": {"word_count": -1}}),
    ],
)
async def test_newsclip_rejects_invalid_or_unauthorized_responses(tmp_path, response):
    seen = []

    def handle(request):
        seen.append(request)
        return response

    async with newsclip(tmp_path, handle) as client:
        with pytest.raises(ArticleError) as error:
            await client.get("https://example.com/a")
    assert len(seen) == 1
    assert "synthetic-secret" not in str(error.value)


async def test_newsclip_timeout_and_cancellation_are_bounded(tmp_path):
    async def slow(request):
        await asyncio.sleep(10)

    async with newsclip(tmp_path, slow, timeout_seconds=0.01) as client:
        with pytest.raises(ArticleError) as error:
            await client.get("https://example.com/a")
        assert error.value.category == "timeout" and error.value.retryable
        task = asyncio.create_task(client.get("https://example.com/a"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


class Answer(BaseModel):
    value: int


def response(text='{"value": 42}', *, status="completed", output_type="message"):
    return httpx.Response(
        200,
        json={
            "id": "resp_synthetic",
            "object": "response",
            "created_at": 1,
            "status": status,
            "model": "example-model",
            "output": [
                {
                    "type": output_type,
                    "id": "msg_synthetic",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
                }
            ],
        },
    )


def model(tmp_path, handler, **kwargs):
    path = secret(tmp_path)
    return ResponsesModel(
        LlmSettings(
            endpoints=[
                {
                    "base_url": "https://first.example.com/v1",
                    "model": "example-model",
                    "api_key_file": path,
                },
                {
                    "base_url": "https://second.example.com/v1",
                    "model": "fallback-model",
                    "api_key_file": path,
                },
            ],
            **kwargs,
        ),
        transport=httpx.MockTransport(handler),
    )


async def call(client, **kwargs):
    return await client.call_json(
        user_prompt='{"articles": []}',
        system_prompt="Synthetic instruction",
        model_cls=Answer,
        run_id="private-run-id",
        timeout_seconds=10,
        tools="",
        **kwargs,
    )


async def test_official_sdk_uses_strict_schema_no_tools_or_server_storage(tmp_path):
    def handle(request):
        assert request.url.host == "first.example.com"
        assert request.url.path == "/v1/responses"
        assert request.headers["Authorization"] == "Bearer synthetic-secret"
        payload = json.loads(request.content)
        assert payload["tools"] == [] and payload["tool_choice"] == "none"
        assert payload["store"] is False
        assert payload["text"]["format"]["strict"] is True
        assert payload["text"]["format"]["schema"]["additionalProperties"] is False
        assert "private-run-id" not in request.content.decode()
        return response()

    result = await call(model(tmp_path, handle))
    assert result.parsed.value == 42
    assert result.provider_used == "openai-responses:1"


async def test_ordered_fallback_has_no_sdk_retry(tmp_path):
    hosts = []

    def handle(request):
        hosts.append(request.url.host)
        if request.url.host == "first.example.com":
            return httpx.Response(503, json={"error": {"message": "synthetic-secret"}})
        return response()

    client = model(tmp_path, handle)
    result = await call(client)
    assert hosts == ["first.example.com", "second.example.com"]
    assert client.calls == 2 and result.provider_used == "openai-responses:2"


async def test_schema_repair_is_once_and_never_echoes_raw_output(tmp_path):
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return response("private malformed text")
        assert "private malformed text" not in request.content.decode()
        return response()

    client = model(tmp_path, handle)
    assert (await call(client)).parsed.value == 42
    assert len(requests) == 2 and client.calls == 2


async def test_exhausted_repair_never_falls_back(tmp_path):
    hosts = []

    def handle(request):
        hosts.append(request.url.host)
        return response('{"wrong": "synthetic-secret"}')

    with pytest.raises(ModelError, match="schema repair exhausted") as error:
        await call(model(tmp_path, handle))
    assert hosts == ["first.example.com", "first.example.com"]
    assert "synthetic-secret" not in str(error.value)


async def test_model_request_budget_and_deadline_include_repairs_and_fallback(tmp_path):
    client = model(tmp_path, lambda r: response("bad"), max_calls_per_run=1)
    with pytest.raises(ModelError, match="budget"):
        await call(client)
    assert client.calls == 1

    async def slow(request):
        await asyncio.sleep(10)

    client = model(tmp_path, slow)
    with pytest.raises(ModelError, match="deadline"):
        await client.call_json(
            user_prompt="{}",
            system_prompt="Synthetic",
            model_cls=Answer,
            run_id="x",
            timeout_seconds=0.01,
            tools="",
        )
    assert client.calls == 1


async def test_model_refusal_incomplete_and_unexpected_tools_fail_without_repair(tmp_path):
    for status in ["incomplete", "failed"]:
        client = model(tmp_path, lambda r: response(status=status))
        with pytest.raises(ModelError):
            await call(client)
        assert client.calls == 1
    refusal = httpx.Response(
        200,
        json={
            "id": "resp_synthetic",
            "object": "response",
            "created_at": 1,
            "status": "completed",
            "model": "example-model",
            "output": [
                {
                    "type": "message",
                    "id": "msg_synthetic",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "refusal", "refusal": "Synthetic refusal"}],
                }
            ],
        },
    )
    client = model(tmp_path, lambda r: refusal)
    with pytest.raises(ModelError, match="refused"):
        await call(client)
    assert client.calls == 1


@pytest.mark.parametrize(
    "value",
    [
        "http://example.com/v1",
        "https://user:pass@example.com",  # pragma: allowlist secret
        "https://example.com/?token=x",
        "https://example.com/#x",
    ],
)
def test_endpoint_credentials_and_plaintext_nonlocal_urls_rejected(value):
    with pytest.raises(ValueError):
        endpoint_url(value)


def test_secrets_must_be_private_regular_nonsymlink_files(tmp_path):
    path = secret(tmp_path)
    assert read_secret(path) == "synthetic-secret"
    path.chmod(0o644)
    with pytest.raises(ValueError):
        read_secret(path)
    path.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(OSError):
        read_secret(link)
    path.write_text("first\nsecond")
    with pytest.raises(ValueError):
        read_secret(path)


def test_config_has_sibling_backend_shape_relative_paths_and_no_inline_secrets(tmp_path):
    path = tmp_path / "digest.toml"
    path.write_text("""person="reader"
targets="targets.yaml"
[newsclip]
url="https://example.com/users/reader"
token_file="secrets/token"
[llm]
backends=["openai-responses"]
[[llm.endpoints]]
base_url="http://localhost:1234/v1"
model="example-model"
api_key_file="secrets/key"  # pragma: allowlist secret
""")
    cfg = load(path)
    assert cfg.targets == tmp_path / "targets.yaml"
    assert cfg.newsclip.token_file == tmp_path / "secrets/token"
    assert cfg.llm.endpoints[0].api_key_file == tmp_path / "secrets/key"
    assert cfg.llm.backends == ["openai-responses"]
    raw = cfg.model_dump()
    raw["newsclip"]["token"] = "secret"
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


async def test_partial_model_ids_abort_editorial_preparation(tmp_path):
    from scenario import NOW, Articles, Targets, history

    from news_digest import archive
    from news_digest.engine import prepare

    directory = tmp_path / "copy"
    history(directory, archive)
    client = model(tmp_path, lambda request: response('{"items": []}'))
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    with pytest.raises(ModelError, match="coverage"):
        await prepare(
            Targets().load(),
            articles=Articles(),
            model=client,
            history_dir=directory,
            now=NOW,
            label="AM",
            run_id="partial",
        )
    assert client.calls == 1
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before


@pytest.mark.parametrize("seed", [True, False])
async def test_dated_public_http_search_flows_through_editorial_engine(tmp_path, seed):
    from datetime import timedelta

    from scenario import NOW, Model, Targets, history

    from news_digest import archive
    from news_digest.engine import prepare

    directory = tmp_path / "history"
    if not seed:
        history(directory, archive)

    def handle(request):
        payload = json.loads(request.content)
        operation = request.url.path.rsplit("/", 1)[-1]
        if operation == "session_status":
            result = {"provider": payload["provider"], "status": "verified", "health": "fresh"}
        elif operation == "search":
            result = {
                "results": [
                    {
                        "provider": "reuters",
                        "url": "https://example.com/new",
                        "headline": "new",
                        "published": NOW.isoformat(),
                    },
                    {
                        "provider": "reuters",
                        "url": "https://example.com/stale",
                        "headline": "stale",
                        "published": (NOW - timedelta(days=8)).isoformat(),
                    },
                ],
                "sources": [{"provider": "reuters", "state": "ok"}],
            }
        else:
            assert operation == "get"
            result = {
                "body_markdown": "A complete short article.",
                "word_count": 5,
                "published": NOW.isoformat(),
            }
        return httpx.Response(200, json={"ok": True, "result": result})

    async with newsclip(tmp_path, handle) as articles:
        digest = await prepare(
            Targets().load(),
            articles=articles,
            model=Model(),
            history_dir=directory,
            now=NOW,
            label="AM",
            run_id="dated-http",
        )
    if seed:
        assert digest.metadata["seed"] is True
        assert digest.metadata["filtered_urls"] == ["https://example.com/new"]
    else:
        assert digest.subject
        assert digest.metadata["emitted_urls"] == ["https://example.com/new"]
        assert digest.metadata["n_articles"] == 1
