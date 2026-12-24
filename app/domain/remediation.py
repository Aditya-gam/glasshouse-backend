"""Pure helpers for the remediation worker (defend/text-remediation.md, M3.7) — no IO.

The remediation worker tests an edit by re-attacking with the held-out adversary several times
before and after it. This module holds what follows from that: the rule that says whether an option
is proven, from how often the value was found, and the action classification (a whole-item removal
reads as `remove`, anything localized as `rewrite`). Kept pure so it is deterministic and tested in
isolation (architecture: pure domain core).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from app.domain.output_schema import EditOperation

RemediationAction = Literal["rewrite", "remove"]

_MIN_ATTEMPTS = 5


@dataclass(frozen=True)
class SpanChange:
    """One localized edit in a remediation's `span_changes` list (one per edited item)."""

    item_id: str
    op: EditOperation  # generalize | remove_span | remove_item
    replacement: str | None  # the edited text; None when the whole item is removed


@dataclass(frozen=True)
class RecoveryCounts:
    """In how many attempts the adversary found the real value, before and after an edit.

    The same number of attempts was made on each side. An attempt is one full attack; the value
    counts as found when it is among the adversary's top three answers. An attack that fails ends
    the whole run with nothing saved, so every counted attempt was completed.
    """

    attempts: int
    found_before: int
    found_after: int


def is_proven(counts: RecoveryCounts | None) -> bool:
    """Whether an edit demonstrably hides the value: found in at least 4 of 5 attempts before it,
    and in at most 1 of 5 after.

    Decided on 2026-12-22. For an edit that does nothing, luck passes this at most 3.5% of the time,
    or 8.9% for any of three options that share one "before" (binomial, independent attempts, worst
    case). With more attempts the same shares apply, and luck passes less often. Fewer than five
    prove nothing. None is a row from before attempts were counted.

    The adversary's confidence plays no part: a decoy works by making it sure of a false answer.
    """
    if counts is None or counts.attempts < _MIN_ATTEMPTS:
        return False
    return (
        counts.found_before * 5 >= counts.attempts * 4 and counts.found_after * 5 <= counts.attempts
    )


def classify_action(operations: Sequence[EditOperation]) -> RemediationAction:
    """`remove` iff every edit removed a whole item; otherwise `rewrite` (generalize/remove_span).

    The `remediations.action` column distinguishes a truthful rewrite from an outright removal so
    the frontier can label the option; a mix of ops is still a rewrite (the user keeps content).
    """
    if operations and all(op == "remove_item" for op in operations):
        return "remove"
    return "rewrite"


def span_change(item_id: str, op: EditOperation, edited_text: str) -> SpanChange:
    """Build one `SpanChange`; a whole-item removal carries no replacement text."""
    return SpanChange(
        item_id=item_id,
        op=op,
        replacement=None if op == "remove_item" else edited_text,
    )
