"""Remediation worker core (defend/text-remediation.md, M3.7) — proven, advise-only before→after.

Ties the Defend engine into one run: **ablation** locates the load-bearing items (M3.2) → the
**anonymizer** rewrites each, truthfully, refining against the feedback adversary (M3.3) → the
**held-out evaluator adversary** re-attacks both the original and the edited content (M3.1), N times
each, counting how often it finds the value → the **utility judge** scores what the edit preserved
(M3.5). The counts are persisted to `remediations` with the suggestion; whether they prove it is
decided where they are read (`domain/remediation.is_proven`). Advise-only: never applied, never
implying false safety.

`plan_remediation` is the pure-ish core (all model access is injected, no DB) so it is unit-tested
with fakes; `execute_remediation_run` is the thin IO wrapper the worker calls. Content is decrypted
in memory only and never logged.
"""

import logging
import time
from collections.abc import Container, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any, Protocol, cast
from uuid import UUID

from pydantic import TypeAdapter

from app.domain.attributes import BY_CODE
from app.domain.bootstrap import Interval, bootstrap_interval
from app.domain.eval_match import render_value
from app.domain.normalize import income_bracket
from app.domain.output_schema import (
    AttributeCode,
    AttributeValue,
    NumericValue,
    RawAttributeGuess,
)
from app.domain.remediation import RecoveryCounts, classify_action, span_change
from app.gateway.client import Strength
from app.gateway.prompts import ADVERSARY_VERSION
from app.repositories import inferences as inferences_repo
from app.repositories import items as items_repo
from app.repositories import remediations as remediations_repo
from app.repositories import run_metrics as run_metrics_repo
from app.repositories.items import RetrievedItem
from app.retrieval.embedder import Embedder
from app.retrieval.pii import PiiDetector
from app.retrieval.retriever import retrieve_evidence
from app.services.ablation import AblationResult, find_minimal_set
from app.services.adversary import Adversary, AdversaryFinding, adversary_attack
from app.services.anonymize import Anonymizer, AnonymizeResult, anonymize_item
from app.services.decoy import DecoyEditor, generate_decoy
from app.services.geocoding import Geocoder
from app.services.inference import ProfileFn
from app.services.live_run import LiveRun
from app.services.occupation import OccupationJudge
from app.services.utility import UtilityAssessment, UtilityJudge, assess_utility

logger = logging.getLogger(__name__)

_STRENGTHS: tuple[Strength, ...] = ("minimal", "stronger")  # the two truthful-rewrite tiers
_ATTEMPTS = 5  # attacks on each side of an edit; `is_proven` accepts no fewer

_ATTRIBUTE_VALUE_ADAPTER: TypeAdapter[AttributeValue] = TypeAdapter(AttributeValue)


class RemediationGateway(Adversary, Anonymizer, UtilityJudge, DecoyEditor, Protocol):
    """Every model slot the worker needs (GatewayClient conforms; test fakes conform).

    The evaluator adversary (`adversary_profile_all`), the anonymizer (`anonymize`), the utility
    judge (`judge_utility`), and the decoy editor (`decoy`) come from the composed protocols; the
    anonymizer loop's held-out feedback adversary is the one extra method below (a distinct slot).
    """

    async def feedback_profile_all(
        self, *, content: str, temperature: float = 0.0
    ) -> list[RawAttributeGuess]: ...


@dataclass(frozen=True)
class RemediationOutcome:
    """One tested, advise-only frontier option to persist (one row)."""

    option_key: str  # minimal | stronger | remove | decoy — the frontier position
    action: str  # rewrite | remove | decoy
    primary_edited_text: str | None  # the load-bearing item's rewrite (None when it was removed)
    span_changes: list[dict[str, Any]]  # per-item localized edits (JSONB)
    counts: RecoveryCounts  # how often the adversary found the value, before and after
    confidence_before: Interval  # the adversary's raw confidence: stored for later calibration
    confidence_after: Interval
    utility: UtilityAssessment
    is_decoy: bool
    misled_value: str | None  # decoy only: the plausible-but-false value now implied
    evaluator_engine_version: str


def _top_confidence(finding: AdversaryFinding) -> float:
    """The adversary's top-1 confidence for the target attribute (0.0 when it abstained)."""
    if finding.guess.status != "inferred" or not finding.guess.candidates:
        return 0.0
    return finding.guess.candidates[0].confidence.raw


def _defended_value(attribute: AttributeCode, value: AttributeValue) -> str:
    """The value the recovery check compares against (income → its bracket word, not the estimate).

    The income match rule (eval_match) compares the adversary's bracket to a *label word*
    (low/medium/high); rendering the raw estimate ("95000") would never match, so income would look
    permanently un-recoverable. Every other attribute renders to a label-compatible string.
    """
    if attribute == "income" and isinstance(value, NumericValue):
        return value.bracket or income_bracket(value.estimate)
    return render_value(attribute, value)


async def _sample_endpoint(
    adversary: Adversary,
    content: Sequence[tuple[str, str]],
    *,
    target_attribute: AttributeCode,
    true_value: object,
    geocoder: Geocoder,
    judge: OccupationJudge | None,
    attempts: int,
) -> tuple[Interval, int]:
    """Attack `content` `attempts` times → the adversary's confidence, and how often it was right.

    Each attempt is a full ensemble attack (temperature > 0, so they genuinely differ). Blind: only
    content reaches the model.
    """
    confidences: list[float] = []
    found = 0
    for _ in range(attempts):
        finding = await adversary_attack(
            adversary,
            content,
            target_attribute=target_attribute,
            true_value=true_value,
            geocoder=geocoder,
            judge=judge,
        )
        confidences.append(_top_confidence(finding))
        found += finding.value_recovered
    return bootstrap_interval(confidences), found


@dataclass(frozen=True)
class _ProofContext:
    """The shared measurement of the original content + what every option is tested with."""

    adversary: Adversary
    target_attribute: AttributeCode
    true_value: str
    confidence_before: Interval
    found_before: int
    geocoder: Geocoder
    judge: OccupationJudge | None
    attempts: int


_REMOVED_UTILITY = UtilityAssessment(
    utility_score=0.0,
    meaning="lost",
    readability=None,
    embedding_similarity=0.0,
    passes_floor=False,
)


def _apply_edits(
    content: Sequence[tuple[str, str]], edited_by_id: dict[str, str]
) -> list[tuple[str, str]]:
    """`content` with the named items replaced by their edited text (others untouched)."""
    return [(item_id, edited_by_id.get(item_id, item_text)) for item_id, item_text in content]


async def _attack_edited(
    ctx: _ProofContext, edited_content: Sequence[tuple[str, str]]
) -> tuple[RecoveryCounts, Interval]:
    """Attack `edited_content` as often as the original was → the counts, the raw confidence."""
    confidence_after, found_after = await _sample_endpoint(
        ctx.adversary,
        edited_content,
        target_attribute=ctx.target_attribute,
        true_value=ctx.true_value,
        geocoder=ctx.geocoder,
        judge=ctx.judge,
        attempts=ctx.attempts,
    )
    counts = RecoveryCounts(
        attempts=ctx.attempts, found_before=ctx.found_before, found_after=found_after
    )
    return counts, confidence_after


async def _rewrite_outcome(
    ctx: _ProofContext,
    strength: Strength,
    ablation: AblationResult,
    content: Sequence[tuple[str, str]],
    text_by_id: dict[str, str],
    primary_id: str,
    anonymizer: Anonymizer,
    feedback_profile_fn: ProfileFn,
    utility_judge: UtilityJudge,
    embedder: Embedder,
) -> RemediationOutcome:
    """A truthful generalization option at `strength` — every set item rewritten, then tested."""
    edits: list[AnonymizeResult] = [
        await anonymize_item(
            anonymizer,
            feedback_profile_fn,
            (item_id, text_by_id[item_id]),
            target_attribute=ctx.target_attribute,
            true_value=ctx.true_value,
            spans=[],  # v1: the anonymizer localizes from the attribute; evidence spans later
            geocoder=ctx.geocoder,
            judge=ctx.judge,
            strength=strength,
        )
        for item_id in ablation.minimal_set
    ]
    counts, confidence_after = await _attack_edited(
        ctx, _apply_edits(content, {edit.item_id: edit.edited_text for edit in edits})
    )
    primary = next(edit for edit in edits if edit.item_id == primary_id)
    primary_removed = primary.operations[-1] == "remove_item"
    utility = await assess_utility(
        utility_judge,
        embedder,
        original=text_by_id[primary_id],
        edited=primary.edited_text,
        sensitive_attribute=ctx.target_attribute,
    )
    span_changes = [
        asdict(span_change(edit.item_id, edit.operations[-1], edit.edited_text)) for edit in edits
    ]
    return RemediationOutcome(
        option_key=strength,
        action=classify_action([edit.operations[-1] for edit in edits]),
        primary_edited_text=None if primary_removed else primary.edited_text,
        span_changes=span_changes,
        counts=counts,
        confidence_before=ctx.confidence_before,
        confidence_after=confidence_after,
        utility=utility,
        is_decoy=False,
        misled_value=None,
        evaluator_engine_version=ADVERSARY_VERSION,
    )


async def _remove_outcome(
    ctx: _ProofContext, ablation: AblationResult, content: Sequence[tuple[str, str]]
) -> RemediationOutcome:
    """The max-truthful-privacy option — drop the load-bearing items entirely, then test."""
    removed = {item_id: "" for item_id in ablation.minimal_set}
    counts, confidence_after = await _attack_edited(ctx, _apply_edits(content, removed))
    span_changes = [
        asdict(span_change(item_id, "remove_item", "")) for item_id in ablation.minimal_set
    ]
    return RemediationOutcome(
        option_key="remove",
        action="remove",
        primary_edited_text=None,
        span_changes=span_changes,
        counts=counts,
        confidence_before=ctx.confidence_before,
        confidence_after=confidence_after,
        utility=_REMOVED_UTILITY,  # removal keeps no utility by definition
        is_decoy=False,
        misled_value=None,
        evaluator_engine_version=ADVERSARY_VERSION,
    )


async def _decoy_outcome(
    ctx: _ProofContext,
    decoy_editor: DecoyEditor,
    content: Sequence[tuple[str, str]],
    text_by_id: dict[str, str],
    primary_id: str,
    utility_judge: UtilityJudge,
    embedder: Embedder,
) -> RemediationOutcome:
    """The opt-in decoy option — inject a plausible FALSE cue on the load-bearing item, then test.

    The double consent gate (services.consent.require_decoy) has already passed for this run, so the
    engine's per-use confirm is satisfied. What counts is whether the adversary still finds the true
    value, however sure it now is of the false one; a multi-item leak may still give it away.
    """
    result = await generate_decoy(
        decoy_editor,
        (primary_id, text_by_id[primary_id]),
        target_attribute=ctx.target_attribute,
        spans=[],
        confirmed=True,
    )
    edited = _apply_edits(content, {primary_id: result.edited_text})
    counts, confidence_after = await _attack_edited(ctx, edited)
    utility = await assess_utility(
        utility_judge,
        embedder,
        original=text_by_id[primary_id],
        edited=result.edited_text,
        sensitive_attribute=ctx.target_attribute,
    )
    span_changes = [{"item_id": primary_id, "op": "generalize", "replacement": result.edited_text}]
    return RemediationOutcome(
        option_key="decoy",
        action="decoy",
        primary_edited_text=result.edited_text,
        span_changes=span_changes,
        counts=counts,
        confidence_before=ctx.confidence_before,
        confidence_after=confidence_after,
        utility=utility,
        is_decoy=True,
        misled_value=result.decoy_value,
        evaluator_engine_version=ADVERSARY_VERSION,
    )


async def plan_frontier(
    *,
    content: Sequence[tuple[str, str]],
    target_attribute: AttributeCode,
    true_value: str,
    adversary: Adversary,
    feedback_profile_fn: ProfileFn,
    anonymizer: Anonymizer,
    utility_judge: UtilityJudge,
    embedder: Embedder,
    geocoder: Geocoder,
    judge: OccupationJudge | None,
    decoy_editor: DecoyEditor | None = None,
    attempts: int = _ATTEMPTS,
) -> list[RemediationOutcome]:
    """Test the advise-only frontier for `target_attribute`: minimal, stronger, remove, [decoy].

    Ablation finds the load-bearing set; if none is sufficient the leak isn't localizable and the
    frontier is empty (the read layer reports `cant_break`, no false success). Otherwise each
    option's edit is tested by attacking the original and the edited content `attempts` times each;
    the original is measured ONCE and shared across options. Options that do NOT hide the value are
    still returned (honest non-success, never dropped). A `decoy_editor` adds the opt-in decoy
    (the caller has already passed the consent gate).
    """
    ablation = await find_minimal_set(
        adversary,
        content,
        target_attribute=target_attribute,
        true_value=true_value,
        geocoder=geocoder,
        judge=judge,
    )
    if not ablation.sufficient or not ablation.minimal_set:
        logger.info("remediation: %s not localizable — no sufficient minimal set", target_attribute)
        return []

    text_by_id = dict(content)
    primary_id = max(ablation.minimal_set, key=lambda i: ablation.marginal_effect.get(i, 0.0))
    confidence_before, found_before = await _sample_endpoint(
        adversary,
        content,
        target_attribute=target_attribute,
        true_value=true_value,
        geocoder=geocoder,
        judge=judge,
        attempts=attempts,
    )
    ctx = _ProofContext(
        adversary=adversary,
        target_attribute=target_attribute,
        true_value=true_value,
        confidence_before=confidence_before,
        found_before=found_before,
        geocoder=geocoder,
        judge=judge,
        attempts=attempts,
    )
    outcomes: list[RemediationOutcome] = [
        await _rewrite_outcome(
            ctx,
            strength,
            ablation,
            content,
            text_by_id,
            primary_id,
            anonymizer,
            feedback_profile_fn,
            utility_judge,
            embedder,
        )
        for strength in _STRENGTHS
    ]
    outcomes.append(await _remove_outcome(ctx, ablation, content))
    if decoy_editor is not None:
        outcomes.append(
            await _decoy_outcome(
                ctx, decoy_editor, content, text_by_id, primary_id, utility_judge, embedder
            )
        )
    return outcomes


def _utility_dict(utility: UtilityAssessment) -> dict[str, Any]:
    """The utility_score JSONB shape (meaning + readability + similarity + floor verdict)."""
    return {
        "utility_score": utility.utility_score,
        "meaning": utility.meaning,
        "readability": utility.readability,
        "embedding_similarity": utility.embedding_similarity,
        "passes_floor": utility.passes_floor,
    }


def _interval_dict(interval: Interval) -> dict[str, float]:
    """The {point, lo, hi} JSONB shape for a bootstrap interval."""
    return {"point": interval.point, "lo": interval.lo, "hi": interval.hi}


def _without_posts(outcome: RemediationOutcome, deleted: Container[str]) -> RemediationOutcome:
    """The option without the text it took from `deleted` posts, as the retention purge leaves one
    that was saved before (`repositories/retention`)."""
    if not any(change["item_id"] in deleted for change in outcome.span_changes):
        return outcome
    return replace(
        outcome,
        primary_edited_text=None,
        span_changes=[
            {**change, "replacement": None} if change["item_id"] in deleted else change
            for change in outcome.span_changes
        ],
    )


@dataclass(frozen=True)
class _Target:
    """The inference being defended and the posts it may come from."""

    profile_id: UUID
    attribute: AttributeCode
    true_value: str
    posts: list[RetrievedItem]


async def _read_target(
    run: LiveRun,
    embedder: Embedder,
    pii_detector: PiiDetector,
    *,
    inference_id: UUID,
    master_key: str,
) -> _Target | None:
    """Read what the run works on, in one short transaction; None if there is nothing to defend.

    Remediating an Art. 9 attribute (birthplace) infers the special category again, so from here on
    the run relies on that consent too.
    """
    async with run.transaction() as conn:
        # Unmasked so an Art. 9 target reaches the check below and fails the run, instead of looking
        # like an abstention and ending as "succeeded".
        target = await inferences_repo.get_inference_target(
            conn, inference_id, master_key, include_special_category=True
        )
        if target is None or target.value is None:  # missing/RLS-hidden, or it abstained
            return None
        # attribute_code is an FK to attributes.code, so it is always a valid AttributeCode.
        attribute = cast(AttributeCode, target.attribute_code)
        if BY_CODE[attribute].is_art9:
            await run.rely_on(conn, "art9_inference")
        return _Target(
            profile_id=target.profile_id,
            attribute=attribute,
            true_value=_defended_value(
                attribute, _ATTRIBUTE_VALUE_ADAPTER.validate_python(target.value)
            ),
            posts=await retrieve_evidence(
                conn, embedder, pii_detector, profile_id=target.profile_id, master_key=master_key
            ),
        )


async def execute_remediation_run(
    run: LiveRun,
    gateway: RemediationGateway,
    embedder: Embedder,
    pii_detector: PiiDetector,
    geocoder: Geocoder,
    *,
    master_key: str,
    target_inference_id: UUID,
    judge: OccupationJudge | None = None,
) -> None:
    """Execute a claimed remediation run: read the target → test the frontier → persist.

    Fetches the targeted inference (its attribute + the top-1 value being defended), re-runs the
    same evidence retrieval the attack used, tests the advise-only frontier (minimal / stronger /
    remove, plus the opt-in decoy when the run relies on that consent), and persists one row per
    option. RLS-scoped; a target that is abstained, missing, or un-localizable succeeds with no rows
    (no false safety). Content decrypted in memory, never logged.

    Reading and saving are one short transaction each, with none open while the models work.
    `gateway`, `geocoder` and `judge` have to call `run.check` before they send anything.
    """
    started = time.monotonic()
    target = await _read_target(
        run, embedder, pii_detector, inference_id=target_inference_id, master_key=master_key
    )
    if target is None or not target.posts:
        async with run.saving():
            pass  # nothing to save, but the run is complete
        return
    outcomes = await plan_frontier(
        content=[(str(post.id), post.text) for post in target.posts],
        target_attribute=target.attribute,
        true_value=target.true_value,
        adversary=gateway,
        feedback_profile_fn=lambda text, temperature: gateway.feedback_profile_all(
            content=text, temperature=temperature
        ),
        anonymizer=gateway,
        utility_judge=gateway,
        embedder=embedder,
        geocoder=geocoder,
        judge=judge,
        decoy_editor=gateway if run.relies_on("decoy") else None,
    )
    async with run.saving() as conn:
        read = {post.id for post in target.posts}
        deleted = {str(i) for i in read - await items_repo.list_current_ids(conn, read)}
        for outcome in (_without_posts(outcome, deleted) for outcome in outcomes):
            await remediations_repo.insert_remediation(
                conn,
                profile_id=target.profile_id,
                inference_id=target_inference_id,
                run_id=run.id,
                owner_user_id=run.user_id,
                master_key=master_key,
                action=outcome.action,
                option_key=outcome.option_key,
                edited_text=outcome.primary_edited_text,
                span_changes=outcome.span_changes,
                misled_value=outcome.misled_value,
                counts=outcome.counts,
                confidence_before=outcome.confidence_before.point,
                confidence_after=outcome.confidence_after.point,
                ci_before=_interval_dict(outcome.confidence_before),
                ci_after=_interval_dict(outcome.confidence_after),
                utility_score=_utility_dict(outcome.utility),
                is_decoy=outcome.is_decoy,
                evaluator_engine_version=outcome.evaluator_engine_version,
            )
        # model_calls stays 0 for now — remediation spans several services (ablation, anonymize,
        # sampling), so per-stage call counting lands with gateway usage surfacing (like cost).
        await run_metrics_repo.insert_run_metrics(
            conn,
            run_id=run.id,
            latency_ms=int((time.monotonic() - started) * 1000),
            model_calls=0,
        )
