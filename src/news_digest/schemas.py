"""Shared dataclasses + pydantic models for the fire pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


@dataclass
class Candidate:
    """One search hit that passed local selection (new + in-window/undated)."""

    issuer: str
    provider: str
    url: str
    headline: str
    snippet: str | None
    published: datetime | None
    score: int | None = None
    reason: str | None = None
    story_key: str | None = None  # event identity, set by triage
    novelty: str | None = None  # "new" | "update" | "repeat"


@dataclass(frozen=True)
class StoryRecord:
    """One story already sent, parsed from `stories:` archive frontmatter."""

    key: str
    issuer: str
    gist: str
    headline: str
    urls: tuple[str, ...]
    published: datetime | None
    emitted_at: datetime


@dataclass
class Cluster:
    """Material candidates sharing (issuer, story_key) within one fire."""

    issuer: str
    story_key: str
    novelty: str  # "new" | "update" (never "repeat")
    members: list[Candidate]  # best first: score desc, published desc
    prior: StoryRecord | None = None  # registry match, set for updates
    reason: str | None = None  # set when the whole cluster defers
    failed_urls: list[str] = field(default_factory=list)  # attempted failures on defer


@dataclass
class Retrieved:
    """One retrieval outcome for a triaged candidate."""

    candidate: Candidate
    # exactly one disposition per candidate that reached the retrieval stage:
    #   full        — Newsclip returned a verified full article; summarisable
    #   stale       — retrieved but Article.published older than the floor
    #   unretrieved — terminal get failure
    # Recoverable get failures and unavailable sessions are deferred instead.
    disposition: str = "unretrieved"
    body_markdown: str = ""
    word_count: int = 0
    retrieved_published: datetime | None = None
    error: str | None = None
    bullets: list[str] = field(default_factory=list)
    relevance: str | None = None
    # story fields: an emitted entry is one story, not one article
    siblings: list[Candidate] = field(default_factory=list)
    story_key: str | None = None
    novelty: str | None = None
    gist: str | None = None  # set by synth; feeds the registry
    prior_gist: str | None = None  # what the reader was already told


class TriageItem(BaseModel):
    input_id: int = Field(ge=1)
    score: int = Field(ge=1, le=5)
    reason: str = Field(min_length=1, max_length=300)
    story_key: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=80)
    novelty: Literal["new", "update", "repeat"]


class TriageOutput(BaseModel):
    items: list[TriageItem]


class SummaryItem(BaseModel):
    input_id: int = Field(ge=1)
    bullets: list[str] = Field(min_length=1, max_length=5)
    relevance: str = Field(min_length=1, max_length=400)
    # ≤ ~30 words; the registry gist future triage passes judge repeats against
    gist: str = Field(min_length=1, max_length=240)


class SynthOutput(BaseModel):
    summaries: list[SummaryItem]


@dataclass
class SourceState:
    """One bounded provider-health signal rendered in a footer."""

    provider: str
    state: str
    reason: str | None = None


@dataclass(frozen=True)
class SessionHealthSummary:
    """The subset of Newsclip session health this consumer acts on."""

    provider: str
    status: str
    health: str | None = None
    consecutive_renewal_failures: int | None = None
    last_renewal_error: str | None = None
