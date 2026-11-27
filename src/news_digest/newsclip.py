"""Bounded async reader for the lightweight Newsclip client's public /api contract.

No person override, account selector, login, acquisition or archive-write API.
The authenticated URL/token pair selects the server-side person's grants.
"""

import asyncio
import json
from typing import Literal

import httpx
from pydantic import AwareDatetime, BaseModel, Field, HttpUrl, ValidationError

from .config import SEARCH_LIMIT
from .ports import ArticleError
from .schemas import SessionHealthSummary, SourceState
from .settings import NewsclipSettings, read_secret


class RemoteFailure(BaseModel):
    category: Literal[
        "usage",
        "operator_action",
        "session_required",
        "content_not_full",
        "provider_defense",
        "timeout",
        "dns",
        "transport",
        "persistence",
    ]
    retryable: bool = False
    retry_after_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    action: Literal[
        "retry_later",
        "renewal_pending",
        "recovery_pending",
        "human_account_check",
        "none",
        "repair_local_infrastructure",
        "open_connections",
    ] = "none"


class NewsclipArticles:
    def __init__(self, settings: NewsclipSettings, *, transport=None):
        self.settings, self.transport = settings, transport
        self.client = None

    async def __aenter__(self):
        token = read_secret(self.settings.token_file)
        self.client = httpx.AsyncClient(
            base_url=self.settings.url,
            headers={"Authorization": "Bearer " + token},
            follow_redirects=False,
            trust_env=False,
            timeout=self.settings.timeout_seconds,
            transport=self.transport,
        )
        return self

    async def __aexit__(self, *_):
        await self.client.aclose()
        self.client = None

    async def request(self, operation: str, **payload):
        if self.client is None:
            raise RuntimeError("Newsclip reader must be opened as an async context")
        try:
            async with asyncio.timeout(self.settings.timeout_seconds):
                async with self.client.stream("POST", "api/" + operation, json=payload) as response:
                    if response.status_code in (401, 403):
                        raise ArticleError("Newsclip rejected access", category="usage")
                    if response.status_code != 200:
                        raise ArticleError(
                            "Newsclip service unavailable",
                            category="transport",
                            retryable=response.status_code == 429 or response.status_code >= 500,
                        )
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 8 * 1024 * 1024:
                            raise ArticleError(
                                "Newsclip response exceeds size limit", category="transport"
                            )
            data = json.loads(body)
            if not isinstance(data, dict) or type(data.get("ok")) is not bool:
                raise ValueError("invalid envelope")
            if not data["ok"]:
                error = RemoteFailure.model_validate(data, strict=True)
                raise ArticleError(
                    "Newsclip read failed",
                    category=error.category,
                    retryable=error.retryable,
                    retry_after_seconds=error.retry_after_seconds,
                    action=error.action,
                )
            return data["result"]
        except (httpx.TimeoutException, TimeoutError):
            raise ArticleError(
                "Newsclip read timed out", category="timeout", retryable=True
            ) from None
        except httpx.HTTPError:
            raise ArticleError(
                "Newsclip transport failed", category="transport", retryable=True
            ) from None
        except (ValueError, KeyError, TypeError):
            raise ArticleError("Newsclip response is invalid", category="transport") from None

    async def session_status(self, provider: str) -> SessionHealthSummary:
        data = await self.request("session_status", provider=provider)
        try:
            health = Health.model_validate(data)
            if health.provider != provider:
                raise ValueError("invalid provider health")
            return SessionHealthSummary(
                provider,
                health.status,
                health.health,
                health.consecutive_renewal_failures,
                "renewal failed" if health.last_renewal_error else None,
            )
        except (KeyError, TypeError, ValueError):
            raise ArticleError("Newsclip health is invalid", category="transport") from None

    async def search(self, query: str):
        data = await self.request(
            "search",
            query=query,
            filters={
                "limit": SEARCH_LIMIT,
                "sort": "balanced",
                "published_after": None,
                "published_before": None,
            },
            providers=None,
        )
        try:
            hits = [Hit.model_validate(row).editorial() for row in data["results"]]
            sources = [
                SourceState(**Source.model_validate(row).model_dump()) for row in data["sources"]
            ]
            return hits, sources
        except (ValidationError, KeyError, TypeError, ValueError):
            raise ArticleError("Newsclip search is invalid", category="transport") from None

    async def get(self, url: str) -> dict:
        data = await self.request("get", url=url)
        try:
            # A successful public get returns only an Article after server-side
            # FULL verification. Article has no access_state field; do not invent
            # one or apply an independent word-count heuristic here.
            article = Body.model_validate(data)
            return article.model_dump(mode="json")
        except (ValidationError, KeyError, TypeError, ValueError):
            raise ArticleError("Newsclip article is invalid", category="transport") from None


class Hit(BaseModel):
    provider: str
    url: HttpUrl
    headline: str
    snippet: str | None = None
    published: AwareDatetime | None = None

    def editorial(self) -> dict:
        # The engine's discovery port consumes datetimes and string URLs.
        # JSON serialization would turn valid dated results back into strings.
        return dict(self.model_dump(), url=str(self.url))


class Body(BaseModel):
    body_markdown: str
    word_count: int = Field(ge=0)
    published: AwareDatetime | None = None


class Source(BaseModel):
    provider: str
    state: str
    reason: str | None = None


class Health(BaseModel):
    provider: str
    status: Literal["verified", "required", "cooldown", "operator_action"]
    health: Literal["fresh", "stale", "degraded"] | None = None
    consecutive_renewal_failures: int | None = Field(default=None, ge=0)
    last_renewal_error: str | None = None
