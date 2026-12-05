"""Integration contracts; no holdings, credentials or transport policy in the engine."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar

from pydantic import BaseModel

from .schemas import SessionHealthSummary, SourceState

if TYPE_CHECKING:
    from .render import Footer, IssuerGroup

M = TypeVar("M", bound=BaseModel)


class ModelError(RuntimeError):
    """A model stage failed; preparation must abort before effects."""

    def __init__(self, message: str, *, auth_failure: bool = False):
        super().__init__(message)
        self.auth_failure = auth_failure


class ArticleError(RuntimeError):
    """Stable read failure metadata used for whole-story deferral."""

    def __init__(
        self,
        message: str,
        *,
        category: str | None = None,
        retryable: bool = False,
        retry_after_seconds: float | None = None,
        action: str | None = None,
    ):
        super().__init__(message)
        self.category = category
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.action = action


@dataclass(frozen=True)
class Target:
    issuer: str
    queries: tuple[str, ...]
    wiki_slug: str | None = None

    def __post_init__(self):
        if not self.issuer.strip() or not self.queries or any(not q.strip() for q in self.queries):
            raise ValueError("target needs an issuer and nonempty search queries")


class TargetSource(Protocol):
    def load(self) -> list[Target]: ...


class ArticleSource(Protocol):
    """One authenticated person's verified articles; no login or save capability."""

    async def session_status(self, provider: str) -> SessionHealthSummary: ...
    async def search(self, query: str) -> tuple[list[dict], list[SourceState]]: ...
    async def get(self, url: str) -> dict: ...


@dataclass(frozen=True)
class ModelResult:
    parsed: BaseModel
    provider_used: str


class ModelClient(Protocol):
    async def call_json(
        self,
        *,
        user_prompt: str,
        system_prompt: str,
        model_cls: type[M],
        run_id: str,
        timeout_seconds: int,
        tools: str,
    ) -> ModelResult: ...


class HtmlRenderer(Protocol):
    """Optional custom HTML renderer matching `news_digest.render.email_html`."""

    def __call__(
        self,
        groups: list[IssuerGroup],
        footer: Footer,
        date_str: str,
        *,
        timezone_name: str = "UTC",
    ) -> str: ...


class DeliverySink(Protocol):
    """Submit once. Any exception leaves an uncertain durable intent."""

    async def send(
        self, *, subject: str, html: str, markdown: str, delivery_key: str
    ) -> str | None: ...


class ArchiveExporter(Protocol):
    """Derived export only: retrying this operation must never submit delivery."""

    def export(self, path: Path) -> None: ...
