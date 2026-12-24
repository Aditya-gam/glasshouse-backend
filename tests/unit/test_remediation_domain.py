"""Unit (M3.7): the pure remediation helpers — the "proven" rule + action classification."""

import pytest

from app.domain.remediation import RecoveryCounts, classify_action, is_proven, span_change


@pytest.mark.parametrize(
    ("attempts", "found_before", "found_after", "proven"),
    [
        (5, 4, 1, True),  # the weakest result that counts
        (5, 3, 1, False),
        (5, 4, 2, False),
        (10, 8, 2, True),  # the same shares of more attempts
        (10, 7, 2, False),
        (10, 8, 3, False),
        (4, 4, 0, False),  # too few attempts to prove anything
    ],
)
def test_proven_needs_four_in_five_before_and_at_most_one_in_five_after(
    attempts: int, found_before: int, found_after: int, proven: bool
) -> None:
    assert is_proven(RecoveryCounts(attempts, found_before, found_after)) is proven


def test_classify_action_remove_only_when_every_op_removes_the_item() -> None:
    assert classify_action(["remove_item", "remove_item"]) == "remove"
    assert classify_action(["generalize"]) == "rewrite"
    assert classify_action(["generalize", "remove_item"]) == "rewrite"  # a mix keeps content
    assert classify_action([]) == "rewrite"  # nothing removed → not a removal


def test_span_change_drops_replacement_only_on_whole_item_removal() -> None:
    generalized = span_change("a", "generalize", "I live near a park")
    assert generalized.replacement == "I live near a park"

    removed = span_change("b", "remove_item", "whatever the model returned")
    assert removed.replacement is None  # a removed item carries no replacement text
