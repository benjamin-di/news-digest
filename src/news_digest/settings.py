"""Explicit portable configuration. Credentials are files, never inline TOML."""

from __future__ import annotations

import os
import stat
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .config import PipelineOptions
from .runner import _COMPONENT


def endpoint_url(value: str) -> str:
    parts = urlsplit(value)
    if (
        not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or (
            parts.scheme != "https"
            and not (parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"})
        )
    ):
        raise ValueError("endpoint requires HTTPS or loopback HTTP without URL credentials")
    return value.rstrip("/") + "/"


def read_secret(path: Path) -> str:
    """Read an owned private regular file without following a final symlink."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("credential file must be owned by the caller with mode 0600")
        secret = stream.read(16385).strip()
    if not secret or len(secret) > 16384 or "\n" in secret or "\r" in secret:
        raise ValueError("credential file must contain one nonempty bounded line")
    return secret


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NewsclipSettings(Strict):
    url: str
    token_file: Path
    timeout_seconds: float = Field(default=120, gt=0, le=300)
    _url = field_validator("url")(endpoint_url)


class ResponsesEndpoint(Strict):
    base_url: str
    api_key_file: Path
    model: str = Field(min_length=1, max_length=200)
    _url = field_validator("base_url")(endpoint_url)


class LlmSettings(Strict):
    backends: list[Literal["openai-responses"]] = Field(
        default_factory=lambda: ["openai-responses"]
    )
    endpoints: list[ResponsesEndpoint] = Field(min_length=1, max_length=3)
    max_calls_per_run: int = Field(default=20, ge=1, le=200)
    request_timeout_seconds: float = Field(default=120, gt=0, le=300)
    max_output_tokens: int = Field(default=16000, ge=100, le=32000)

    @field_validator("backends")
    @classmethod
    def supported(cls, value):
        if value != ["openai-responses"]:
            raise ValueError("select the openai-responses backend once")
        return value


class SmtpSettings(Strict):
    host: str = Field(min_length=1)
    port: int = Field(default=587, ge=1, le=65535)
    tls: Literal["starttls", "implicit"] = "starttls"
    username: str | None = None
    password_file: Path | None = None
    sender: str
    recipients: list[str] = Field(min_length=1)
    timeout_seconds: float = Field(default=30, gt=0, le=120)

    @model_validator(mode="after")
    def credentials(self):
        if bool(self.username) != bool(self.password_file):
            raise ValueError("SMTP username and password file must be supplied together")
        # Envelope addresses are individual mailbox addresses, not display names.
        for address in [self.sender, *self.recipients]:
            if (
                not address.isascii()
                or address.count("@") != 1
                or any(c.isspace() or c in ",;<>" for c in address)
                or not all(address.split("@"))
            ):
                raise ValueError("use individual SMTP mailbox addresses")
        return self


class DeliverySettings(Strict):
    kind: Literal["file", "smtp"] = "file"
    directory: Path = Path("output")
    smtp: SmtpSettings | None = None

    @model_validator(mode="after")
    def selected(self):
        if (self.kind == "smtp") != (self.smtp is not None):
            raise ValueError("SMTP configuration must match the selected delivery kind")
        return self


class Settings(Strict):
    person: str
    timezone: str = "UTC"
    targets: Path
    journal: Path = Path("state/journal.sqlite")
    newsclip: NewsclipSettings
    llm: LlmSettings
    delivery: DeliverySettings = Field(default_factory=DeliverySettings)
    max_articles_per_fire: int = Field(default=20, ge=1)
    search_concurrency: int = Field(default=2, ge=1, le=20)
    timeout_synth_seconds: int = Field(default=300, ge=1, le=1200)

    @field_validator("person")
    @classmethod
    def person_key(cls, value):
        if not _COMPONENT.fullmatch(value):
            raise ValueError("invalid person key")
        return value

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value):
        from zoneinfo import ZoneInfo

        ZoneInfo(value)
        return value

    def pipeline(self) -> PipelineOptions:
        return PipelineOptions(
            self.max_articles_per_fire, self.search_concurrency, self.timeout_synth_seconds
        )


def load(path: Path) -> Settings:
    """Resolve all relative paths against the config, independent of working directory."""
    settings = Settings.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
    root = path.resolve().parent

    def absolute(value):
        return value.expanduser() if value.expanduser().is_absolute() else root / value.expanduser()

    newsclip = settings.newsclip.model_copy(
        update={"token_file": absolute(settings.newsclip.token_file)}
    )
    endpoints = [
        e.model_copy(update={"api_key_file": absolute(e.api_key_file)})
        for e in settings.llm.endpoints
    ]
    delivery = settings.delivery.model_copy(
        update={"directory": absolute(settings.delivery.directory)}
    )
    if delivery.smtp:
        smtp = delivery.smtp
        delivery = delivery.model_copy(
            update={
                "smtp": smtp.model_copy(
                    update={
                        "password_file": absolute(smtp.password_file)
                        if smtp.password_file
                        else None
                    }
                )
            }
        )
    return settings.model_copy(
        update={
            "targets": absolute(settings.targets),
            "journal": absolute(settings.journal),
            "newsclip": newsclip,
            "llm": settings.llm.model_copy(update={"endpoints": endpoints}),
            "delivery": delivery,
        }
    )
