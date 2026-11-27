"""Captured synthetic inputs shared by offline parity and boundary tests."""

import json
from datetime import datetime, timedelta, timezone

from news_digest.ports import ModelResult, Target
from news_digest.schemas import SessionHealthSummary, SourceState

NOW = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


class Targets:
    def load(self):
        return [Target("Example Corp", ("Example Corp",), "example-corp")]


class Articles:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def session_status(self, provider):
        return SessionHealthSummary(provider, "missing" if provider == "ft" else "verified")

    async def search(self, query):
        assert query == "Example Corp"
        rows = []
        for key in ["new", "sibling", "repeat", "update", "routine", "stale", "defer"]:
            rows.append(
                dict(
                    provider="ft" if key == "defer" else "reuters",
                    url="https://example.com/" + key,
                    headline=key,
                    snippet="Synthetic publisher context",
                    published=None,
                )
            )
        return rows, [SourceState("reuters", "ok")]

    async def get(self, url):
        return dict(
            body_markdown="Synthetic verified body. " * 10,
            word_count=40,
            published=(NOW - timedelta(days=8) if url.endswith("stale") else NOW).isoformat(),
        )


class Model:
    async def call_json(self, **kwargs):
        payload = json.loads(kwargs["user_prompt"])
        assert kwargs["tools"] == ""
        if "issuers" in payload:
            items = []
            for group in payload["issuers"]:
                for c in group["candidates"]:
                    key = c["headline"]
                    items.append(
                        dict(
                            input_id=c["input_id"],
                            score=1 if key == "routine" else 4,
                            reason="synthetic reason",
                            story_key="new" if key == "sibling" else key,
                            novelty=key if key in ("repeat", "update") else "new",
                        )
                    )
            output = dict(items=list(reversed(items)))
        else:
            output = dict(
                summaries=[
                    dict(
                        input_id=a["input_id"],
                        bullets=["A concrete synthetic development."],
                        relevance="Material to the issuer.",
                        gist="Synthetic story so far: " + a["headline"],
                    )
                    for a in reversed(payload["articles"])
                ]
            )
        return ModelResult(kwargs["model_cls"].model_validate(output), "fixture")


def history(directory, archive_module):
    archive_module.write(
        directory,
        archive_module.filename_for(NOW - timedelta(days=1), "AM"),
        dict(
            ts=(NOW - timedelta(days=1)).isoformat(),
            emitted_urls=["https://example.com/old"],
            filtered_urls=[],
            stories=[
                dict(
                    key=key,
                    issuer="Example Corp",
                    gist="Prior " + key,
                    headline="Prior synthetic story",
                    urls=["https://example.com/old-" + key],
                    published=None,
                    emitted_at=(NOW - timedelta(days=1)).isoformat(),
                )
                for key in ["repeat", "update"]
            ],
        ),
        "Prior synthetic archive",
    )
