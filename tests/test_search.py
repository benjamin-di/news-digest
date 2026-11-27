"""Bounded multi-alias discovery behavior."""

from __future__ import annotations

from datetime import datetime, timezone

from news_digest import engine as main
from news_digest.ports import Target as Company
from news_digest.schemas import SourceState

NOW = datetime(2026, 9, 8, tzinfo=timezone.utc)


def _hit(url: str) -> dict:
    return {
        "provider": "reuters",
        "url": url,
        "headline": "Example Bank reports an update",
        "snippet": None,
        "published": NOW,
    }


async def test_alias_results_are_merged_and_deduplicated() -> None:
    calls: list[str] = []

    class Client:
        async def search(self, query: str):
            calls.append(query)
            if query == "Example Retail Bank":
                return [
                    _hit("https://example.com/shared"),
                    _hit("https://example.com/market"),
                ], []
            return [
                _hit("https://example.com/shared"),
                _hit("https://example.com/legal"),
            ], []

    candidates, issues, n_hits = await main._search_all(
        Client(),
        [
            Company(
                "Example Bank",
                ("Example Retail Bank", "Example Bank"),
            )
        ],
        set(),
        1,
        NOW,
    )

    assert calls == ["Example Retail Bank", "Example Bank"]
    assert {candidate.url for candidate in candidates} == {
        "https://example.com/shared",
        "https://example.com/market",
        "https://example.com/legal",
    }
    assert issues == []
    assert n_hits == 3


async def test_one_alias_failure_preserves_successful_results() -> None:
    class Client:
        async def search(self, query: str):
            if query == "Example Bank":
                raise RuntimeError("provider transport failed")
            return [_hit("https://example.com/market")], [SourceState("reuters", "ok")]

    candidates, issues, n_hits = await main._search_all(
        Client(),
        [
            Company(
                "Example Bank",
                ("Example Retail Bank", "Example Bank"),
            )
        ],
        set(),
        1,
        NOW,
    )

    assert [candidate.url for candidate in candidates] == ["https://example.com/market"]
    assert [(issue.provider, issue.state) for issue in issues] == [("search", "partial")]
    assert n_hits == 1


async def test_empty_successful_alias_makes_other_failure_partial() -> None:
    class Client:
        async def search(self, query: str):
            if query == "Example Bank":
                raise RuntimeError("provider transport failed")
            return [], []

    candidates, issues, n_hits = await main._search_all(
        Client(),
        [
            Company(
                "Example Bank",
                ("Example Retail Bank", "Example Bank"),
            )
        ],
        set(),
        1,
        NOW,
    )

    assert candidates == []
    assert [(issue.provider, issue.state) for issue in issues] == [("search", "partial")]
    assert n_hits == 0
