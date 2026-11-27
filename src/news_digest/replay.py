"""Offline captured-input ports. Captures are explicit local documents, never network."""

import hashlib
import json
from pathlib import Path

from .config import SESSION_PROVIDERS
from .newsclip import Hit
from .ports import ArticleError, ModelResult, Target
from .schemas import SessionHealthSummary, SourceState


def request_key(system_prompt: str, user_prompt: str, schema_name: str) -> str:
    return hashlib.sha256(
        json.dumps([system_prompt, user_prompt, schema_name]).encode()
    ).hexdigest()


class Capture:
    def __init__(self, path: Path):
        self.data = json.loads(path.read_text(encoding="utf-8"))
        if self.data.get("version") != 1:
            raise ValueError("unsupported capture version")
        if not set(SESSION_PROVIDERS).issubset(self.data["sessions"]):
            raise ValueError("capture must contain all session status inputs")
        self.missing = False

    def load(self):
        return [
            Target(row["issuer"], tuple(row["queries"]), row.get("wiki_slug"))
            for row in self.data["targets"]
        ]

    def history(self, directory: Path):
        from .journal import _filename

        for row in self.data["history"]:
            _filename(row["filename"])
            (directory / row["filename"]).write_text(row["document"], encoding="utf-8")

    async def session_status(self, provider):
        return SessionHealthSummary(provider=provider, **self.data["sessions"][provider])

    def _read(self, collection, key):
        try:
            row = self.data[collection][key]
        except KeyError:
            self.missing = True
            raise ArticleError("capture input is missing") from None
        if "error" in row:
            error = row["error"]
            raise ArticleError(
                "captured read failure",
                category=error.get("category"),
                retryable=error.get("retryable", False),
                retry_after_seconds=error.get("retry_after_seconds"),
                action=error.get("action"),
            )
        return row

    async def search(self, query):
        row = self._read("searches", query)
        return [Hit.model_validate(hit).editorial() for hit in row["results"]], [
            SourceState(**source) for source in row["sources"]
        ]

    async def get(self, url):
        return self._read("articles", url)

    async def call_json(
        self, *, user_prompt, system_prompt, model_cls, run_id, timeout_seconds, tools
    ):
        if tools != "":
            raise ValueError("capture model cannot use tools")
        key = request_key(system_prompt, user_prompt, model_cls.__name__)
        if key not in self.data["model_outputs"]:
            self.missing = True
            raise ValueError("capture model input is missing")
        row = self.data["model_outputs"][key]
        return ModelResult(model_cls.model_validate(row["output"]), row.get("provider", "capture"))
