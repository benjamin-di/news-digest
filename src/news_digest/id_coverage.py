"""Exact model-output ID coverage contract for triage and synth."""

from __future__ import annotations

from collections import Counter
from typing import Iterable

from .ports import ModelError as AgentCallError


def require_exact_id_coverage(
    expected: Iterable[int],
    actual: Iterable[int],
    *,
    stage: str,
) -> None:
    """Fail when model output omits, invents, or duplicates an input ID."""
    expected_counts = Counter(expected)
    actual_counts = Counter(actual)
    if expected_counts == actual_counts:
        return

    missing = list((expected_counts - actual_counts).elements())
    unexpected = list((actual_counts - expected_counts).elements())
    duplicates = sorted(input_id for input_id, count in actual_counts.items() if count > 1)
    raise AgentCallError(
        f"{stage} input ID coverage mismatch: "
        f"missing={missing[:3]!r} unexpected={unexpected[:3]!r} "
        f"duplicates={duplicates[:3]!r}"
    )
