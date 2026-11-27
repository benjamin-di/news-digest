"""require_exact_id_coverage: exact model-output ID contracts."""

from __future__ import annotations

import pytest

from news_digest.id_coverage import require_exact_id_coverage
from news_digest.ports import ModelError as AgentCallError


@pytest.mark.parametrize(
    ("actual", "detail"),
    [
        ([1, 1], "duplicates"),
        ([1, 3], "unexpected"),
        ([1], "missing"),
    ],
)
def test_exact_id_coverage_rejects_incomplete_output(actual, detail):
    with pytest.raises(AgentCallError, match=detail):
        require_exact_id_coverage(
            [1, 2],
            actual,
            stage="test",
        )


def test_exact_id_coverage_accepts_exact_match():
    require_exact_id_coverage([1, 2], [2, 1], stage="test")
