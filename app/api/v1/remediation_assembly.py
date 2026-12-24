"""Pure assembly of the defend-screen `RemediationRead` from persisted frontier rows (M3.8).

No IO: the router fetches the rows + target + original item texts, then this shapes them into the
DTO. `status` is honest — `proven` only when an option is (`domain/remediation.is_proven`),
`within_noise` when options exist but none is proven, `cant_break` when the leak could not be
localized (no options). The FE receives each option's original + edited text and
computes the highlight diff itself (segs is left unset). Content is never logged.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal, cast

from app.api.v1.schemas import (
    DefendEdit,
    DefendOptionRead,
    DefendTarget,
    RecoveryCount,
    Reliability,
    RemediationRead,
)
from app.domain.calibration import calibrate_interval
from app.domain.remediation import is_proven
from app.repositories.remediations import FrontierRow

_OptionKey = Literal["minimal", "stronger", "remove", "decoy"]

_OPTION_NAME: dict[str, str] = {
    "minimal": "Light edit",
    "stronger": "Stronger edit",
    "remove": "Remove",
    "decoy": "Decoy (opt-in)",
}
_OPTION_DESC: dict[str, str] = {
    "minimal": "Generalize the leaking cue — keeps the most of what you said.",
    "stronger": "A broader abstraction — more privacy, less detail.",
    "remove": "Delete the item — maximum truthful privacy.",
    "decoy": "Publish a plausible FALSE cue — deception; the truthful options are shown alongside.",
}
_UTILITY_LABEL: dict[str, str] = {
    "fully": "Fully preserved",
    "mostly": "Mostly preserved",
    "partially": "Partially preserved",
    "lost": "Meaning lost",
}


def _reliability(
    interval: dict[str, Any], point: Decimal, calibration: Mapping[float, Decimal]
) -> Reliability | None:
    """The calibrated form of a persisted raw {point, lo, hi}, or None: the raw is never shown."""
    p = float(point)
    calibrated = calibrate_interval(
        (p, float(interval.get("lo", p)), float(interval.get("hi", p))), calibration
    )
    if calibrated is None:
        return None
    return Reliability(point=calibrated[0], lo=calibrated[1], hi=calibrated[2])


def _utility_int(utility_score: dict[str, Any]) -> int | None:
    """The 0..100 utility percentage from the stored 0..1 score, or None when absent."""
    raw = utility_score.get("utility_score")
    return None if raw is None else round(float(raw) * 100)


def _edits(row: FrontierRow, item_texts: dict[str, str]) -> list[DefendEdit]:
    """One DefendEdit per change; the FE diffs `original` vs `edited` (segs left unset)."""
    edits: list[DefendEdit] = []
    for change in row.span_changes:
        item_id = str(change.get("item_id", ""))
        removed = change.get("op") == "remove_item"
        edits.append(
            DefendEdit(
                src=item_id,
                date="",  # the item's post date is not surfaced in the read yet (v1)
                original=item_texts.get(item_id),
                edited=None if removed else change.get("replacement"),
                remove=True if removed else None,
                decoy=True if row.is_decoy else None,
                note=row.misled_value if row.is_decoy else None,
            )
        )
    return edits


def _option(
    row: FrontierRow, item_texts: dict[str, str], calibration: Mapping[float, Decimal]
) -> DefendOptionRead:
    return DefendOptionRead(
        key=cast(_OptionKey, row.option_key),
        name=_OPTION_NAME.get(row.option_key, row.option_key),
        desc=_OPTION_DESC.get(row.option_key, ""),
        truthful=not row.is_decoy,
        opt_in=True if row.is_decoy else None,
        remove=True if row.action == "remove" else None,
        after=_reliability(row.ci_after, row.confidence_after, calibration),
        proven=is_proven(row.counts),
        recovery=(
            None
            if row.counts is None
            else RecoveryCount(found=row.counts.found_after, attempts=row.counts.attempts)
        ),
        misled=row.misled_value,
        utility=_utility_int(row.utility_score),
        utility_label=_UTILITY_LABEL.get(str(row.utility_score.get("meaning")), "Unknown"),
        edits=_edits(row, item_texts),
    )


def _status(rows: list[FrontierRow]) -> Literal["proven", "within_noise"]:
    """proven if any option is a proven win, else within_noise."""
    return "proven" if any(is_proven(row.counts) for row in rows) else "within_noise"


def assemble_remediation(
    *,
    attribute: str,
    value: str,
    rows: list[FrontierRow],
    item_texts: dict[str, str],
    calibration: Mapping[float, Decimal],
) -> RemediationRead:
    """Shape a persisted frontier into the advise-only `RemediationRead` (target + options).

    `calibration` is the adversary's map. While it is empty every reliability is null; once the
    adversary is benchmarked, the same frontiers read as calibrated.
    """
    first = rows[0]  # the before endpoint is measured once and shared by every option
    return RemediationRead(
        status=_status(rows),
        target=DefendTarget(
            attribute=attribute,
            value=value,
            before=_reliability(first.ci_before, first.confidence_before, calibration),
            recovery=(
                None
                if first.counts is None
                else RecoveryCount(found=first.counts.found_before, attempts=first.counts.attempts)
            ),
        ),
        options=[_option(row, item_texts, calibration) for row in rows],
    )


def assemble_cant_break(
    *, attribute: str, value: str, before: Reliability | None
) -> RemediationRead:
    """The honest result when no edit was found. `before` is the inference's own reliability, from
    the attack engine: the adversary made no attempts here, so `recovery` is null."""
    return RemediationRead(
        status="cant_break",
        target=DefendTarget(attribute=attribute, value=value, before=before, recovery=None),
        options=[],
    )
