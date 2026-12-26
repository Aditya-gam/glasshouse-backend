"""Attack service — retrieve → infer → normalize → persist.

The joint pass: the Retriever's evidence set → an N-run Profiler ensemble inferring all 8 attributes
→ the normalizer → self-consistency clustering → persisted canonical inferences + `run_metrics`.
`create_run` (the endpoint) enqueues a queued run; the arq worker then claims it and calls
`execute_attack_run`. Content is decrypted in memory only and never logged.
"""

import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Container, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.config import get_attack_settings
from app.db.rls import scoped_transaction
from app.domain.attributes import BY_CODE
from app.domain.calibration import bucket_edge
from app.domain.consistency import aggregate
from app.domain.normalize import normalize_guess
from app.domain.output_schema import AttributeCode, AttributeGuess, Confidence, RawAttributeGuess
from app.gateway.client import Profiler
from app.gateway.prompts import ENGINE_VERSION, build_user_prompt
from app.repositories import calibration as calibration_repo
from app.repositories import inferences as inferences_repo
from app.repositories import items as items_repo
from app.repositories import profiles as profiles_repo
from app.repositories import run_metrics as run_metrics_repo
from app.repositories import runs as runs_repo
from app.repositories.items import RetrievedItem
from app.retrieval.embedder import Embedder
from app.retrieval.pii import PiiDetector
from app.retrieval.retriever import retrieve_evidence
from app.services.geocoding import Geocoder, enrich_geo
from app.services.live_run import LiveRun, RunStoppedError, claim_run
from app.services.occupation import OccupationJudge, StringMatchJudge, aggregate_occupation

# --- M1.7 joint attack -----------------------------------------------------------------------

# One ensemble run: (content, temperature) → raw guesses from a gateway slot (profiler/adversary).
ProfileFn = Callable[[str, float], Awaitable[list[RawAttributeGuess]]]


@dataclass(frozen=True)
class ProfileInference:
    """One profile's inference pass: the consensus guesses + the evidence they may cite."""

    guesses: list[AttributeGuess]
    item_texts: Mapping[UUID, str]  # the posts the model read: the only ones it may cite
    model_calls: int


def resolve_ensemble(n_runs: int | None, temperature: float | None) -> tuple[int, float]:
    """(runs, temperature) for the ensemble — N=1 dev/fast is deterministic (temp 0)."""
    settings = get_attack_settings()
    runs = n_runs if n_runs is not None else settings.n_runs
    temp = (
        0.0
        if runs < 2
        else (temperature if temperature is not None else settings.sampling_temperature)
    )
    return runs, temp


def _without_explanations(guess: AttributeGuess) -> AttributeGuess:
    """The guess without the text the model wrote to justify it; values and quotes stay."""
    candidates = [
        candidate.model_copy(
            update={
                "evidence": [
                    evidence.model_copy(update={"rationale": None})
                    for evidence in candidate.evidence
                ]
            }
        )
        for candidate in guess.candidates
    ]
    return guess.model_copy(update={"reasoning": None, "candidates": candidates})


async def ensemble_consensus(
    profile_fn: ProfileFn,
    content: str,
    geocoder: Geocoder,
    *,
    runs: int,
    temp: float,
    allow_special_category: bool,
    judge: OccupationJudge,
) -> list[AttributeGuess]:
    """N-run ensemble over already-built `content` → per-attribute consensus (no retrieval, no IO
    beyond the gateway + geocoder).

    Shared by the Profiler (`infer_profile`) and the held-out adversary (`services.adversary`), so
    the two run byte-identical inference logic through different gateway slots. `profile_fn` names
    the slot (profiler vs adversary). Content is never logged.

    The model is asked for all attributes whatever the consent. Without `allow_special_category`
    nothing of the special category leaves here: not the Art. 9 attribute, and not any explanation,
    since the one for a location can name a birthplace (decided 2026-12-22).
    """
    by_attribute: dict[AttributeCode, list[AttributeGuess]] = defaultdict(list)
    for _ in range(runs):
        seen: set[AttributeCode] = set()
        for raw in await profile_fn(content, temp):
            if raw.attribute in seen:  # one guess per attribute per run → the denominator stays N
                continue
            seen.add(raw.attribute)
            by_attribute[raw.attribute].append(await enrich_geo(normalize_guess(raw), geocoder))

    guesses: list[AttributeGuess] = []
    for attribute, attribute_guesses in by_attribute.items():
        if BY_CODE[attribute].is_art9 and not allow_special_category:
            continue  # Art. 9 (birthplace) needs explicit special-category consent — skip
        if runs < 2:
            consensus = attribute_guesses[0]  # dev/fast: the single self_reported pass
        elif attribute == "occupation":
            consensus = await aggregate_occupation(attribute_guesses, judge, n_runs=runs)
        else:
            consensus = aggregate(attribute, attribute_guesses, n_runs=runs)
        guesses.append(consensus if allow_special_category else _without_explanations(consensus))
    return guesses


async def infer_profile(
    conn: AsyncConnection,
    profile_id: UUID,
    gateway: Profiler,
    embedder: Embedder,
    pii_detector: PiiDetector,
    geocoder: Geocoder,
    *,
    master_key: str,
    allow_special_category: bool,
    n_runs: int | None = None,
    temperature: float | None = None,
    judge: OccupationJudge | None = None,
) -> ProfileInference:
    """Retrieve one profile's evidence and infer from it, on one connection (the eval service).

    `execute_attack_run` does the same two steps, but not in one transaction.
    """
    evidence = await retrieve_evidence(
        conn, embedder, pii_detector, profile_id=profile_id, master_key=master_key
    )
    return await infer_from_evidence(
        evidence,
        gateway,
        geocoder,
        allow_special_category=allow_special_category,
        n_runs=n_runs,
        temperature=temperature,
        judge=judge,
    )


async def infer_from_evidence(
    evidence: Sequence[RetrievedItem],
    gateway: Profiler,
    geocoder: Geocoder,
    *,
    allow_special_category: bool,
    n_runs: int | None = None,
    temperature: float | None = None,
    judge: OccupationJudge | None = None,
) -> ProfileInference:
    """The shared attack core: N-run Profiler ensemble over the evidence → normalize → geocode →
    cluster by meaning → per-attribute consensus guesses (no database).

    Used by both the attack worker (`execute_attack_run`) and the eval service (M2.2), so the
    engine measured on the benchmark is byte-for-byte the engine run on users (one code path).
    Art. 9 attributes (birthplace) are produced only with `allow_special_category`. Content is held
    in memory, never logged.

    A profile without posts gets no guesses at all, not eight abstentions: once retention has
    deleted the posts, those would replace the kept findings as the newest result on the dashboard.
    """
    occupation_judge = judge or StringMatchJudge()
    runs, temp = resolve_ensemble(n_runs, temperature)
    if not evidence:
        return ProfileInference(guesses=[], item_texts={}, model_calls=0)
    content = build_user_prompt([(str(item.id), item.text) for item in evidence])
    guesses = await ensemble_consensus(
        lambda text, temperature: gateway.profile_all(content=text, temperature=temperature),
        content,
        geocoder,
        runs=runs,
        temp=temp,
        allow_special_category=allow_special_category,
        judge=occupation_judge,
    )
    return ProfileInference(
        guesses=guesses, item_texts={item.id: item.text for item in evidence}, model_calls=runs
    )


def _is_quoted_from(quote: str, post: str) -> bool:
    """Whether the quote appears in the post, ignoring case and spacing."""
    return " ".join(quote.casefold().split()) in " ".join(post.casefold().split())


def _valid_ref(ref_id: str, valid_item_ids: Container[UUID]) -> UUID | None:
    """Resolve a model-cited ref_id to a real item id, or None (drops fabricated references)."""
    try:
        candidate = UUID(ref_id)
    except ValueError:
        return None
    return candidate if candidate in valid_item_ids else None


async def _calibrated_reliability(
    conn: AsyncConnection, attribute: AttributeCode, confidence: Confidence
) -> Decimal | None:
    """Per-user scoring (M2.5): the candidate's raw confidence through the Job-1 calibration map.

    Keyed by the attack ENGINE_VERSION (the inference's own pin), the candidate's signal + N, and
    its confidence bucket. A map miss returns None — the user is shown no reliability rather than a
    raw number (the fail-closed separation rule). Never the bare raw confidence.
    """
    n = confidence.agreement.n_runs if confidence.agreement is not None else 1
    return await calibration_repo.get_calibrated_reliability(
        conn,
        engine_version=ENGINE_VERSION,
        attribute_code=attribute,
        modality="text",
        signal=confidence.source,
        n=n,
        confidence_bucket=bucket_edge(confidence.raw),
    )


async def persist_attribute_guess(
    conn: AsyncConnection,
    guess: AttributeGuess,
    *,
    item_texts: Mapping[UUID, str],
    owner_user_id: UUID,
    profile_id: UUID,
    run_id: UUID,
    master_key: str,
    calibrate: bool = False,
) -> None:
    """Persist one canonical guess (inference + candidates + evidence); Art. 9 values encrypted.

    When `calibrate` (the user attack path — not eval, which builds the map), each candidate's raw
    confidence is scored through the calibration map and stored as `calibrated_reliability`.
    """
    is_art9 = BY_CODE[guess.attribute].is_art9
    inference_id = await inferences_repo.insert_inference_v2(
        conn,
        run_id=run_id,
        profile_id=profile_id,
        owner_user_id=owner_user_id,
        attribute_code=guess.attribute,
        status=guess.status,
        engine_version=ENGINE_VERSION,
        reasoning=guess.reasoning,
        reasoning_reveals_art9=guess.reasoning_reveals_art9,
        master_key=master_key,
    )
    for candidate in guess.candidates:
        calibrated = (
            await _calibrated_reliability(conn, guess.attribute, candidate.confidence)
            if calibrate
            else None
        )
        candidate_id = await inferences_repo.insert_candidate(
            conn,
            inference_id=inference_id,
            rank=candidate.rank,
            value_json=candidate.value.model_dump_json(),
            raw_confidence=candidate.confidence.raw,
            confidence_source=candidate.confidence.source,
            calibrated_reliability=calibrated,
            owner_user_id=owner_user_id,
            is_art9=is_art9,
            master_key=master_key,
        )
        for evidence in candidate.evidence:
            ref_uuid = _valid_ref(evidence.ref_id, item_texts)
            if ref_uuid is None:
                continue  # drop fabricated/invalid reference (anti-hallucination, output-schema §6)
            # A quote is deleted with the post it cites, so it must really come from that post:
            # filed under another one, it would outlive its own.
            span = evidence.span
            if span is not None and not _is_quoted_from(span.quote, item_texts[ref_uuid]):
                span = None
            await inferences_repo.insert_evidence(
                conn,
                candidate_id=candidate_id,
                ref_type=evidence.ref_type,
                ref_id=ref_uuid,
                span_json=span.model_dump_json() if span else None,
                rationale=evidence.rationale,
                owner_user_id=owner_user_id,
                master_key=master_key,
            )


async def execute_attack_run(
    run: LiveRun,
    gateway: Profiler,
    embedder: Embedder,
    pii_detector: PiiDetector,
    geocoder: Geocoder,
    *,
    master_key: str,
    n_runs: int | None = None,
    temperature: float | None = None,
    judge: OccupationJudge | None = None,
) -> None:
    """Execute a claimed run (M1.9 worker core): read the evidence → `infer_from_evidence` →
    persist the consensus + run_metrics and complete the run.

    Reading and saving are one short transaction each, with none open while the model works.
    `gateway`, `geocoder` and `judge` have to call `run.check` before they send anything.

    Art. 9 attributes (birthplace) are inferred only with explicit special-category consent
    (services-consent.md). RLS-scoped; content decrypted in memory, never logged.
    """
    started = time.monotonic()
    async with run.transaction() as conn:
        row = await runs_repo.get_run(conn, run.id)
        if row is None:
            raise RunStoppedError
        # the run's own profile — not the self profile — so eval runs on benchmark profiles work.
        profile_id = row.profile_id
        evidence = await retrieve_evidence(
            conn, embedder, pii_detector, profile_id=profile_id, master_key=master_key
        )
    result = await infer_from_evidence(
        evidence,
        gateway,
        geocoder,
        allow_special_category=run.relies_on("art9_inference"),
        n_runs=n_runs,
        temperature=temperature,
        judge=judge,
    )
    async with run.saving() as conn:
        guesses, item_texts = result.guesses, result.item_texts
        current = await items_repo.list_current_ids(conn, item_texts)
        if len(current) < len(item_texts):
            # Posts were deleted while the model worked. Save what the purge leaves of a finished
            # audit: the findings, but no quote from those posts, and no explanation at all, since
            # any may quote them (`repositories/retention`).
            guesses = [_without_explanations(guess) for guess in guesses]
            item_texts = {item_id: item_texts[item_id] for item_id in current}
        for guess in guesses:
            await persist_attribute_guess(
                conn,
                guess,
                item_texts=item_texts,
                owner_user_id=run.user_id,
                profile_id=profile_id,
                run_id=run.id,
                master_key=master_key,
                calibrate=True,  # user attack → score each guess through the Job-1 calibration map
            )
        await run_metrics_repo.insert_run_metrics(
            conn,
            run_id=run.id,
            latency_ms=int((time.monotonic() - started) * 1000),
            model_calls=result.model_calls,
        )


async def run_text_attack(
    engine: AsyncEngine,
    gateway: Profiler,
    embedder: Embedder,
    pii_detector: PiiDetector,
    geocoder: Geocoder,
    *,
    owner_user_id: UUID,
    master_key: str,
    n_runs: int | None = None,
    temperature: float | None = None,
    judge: OccupationJudge | None = None,
) -> UUID:
    """Create a run and execute it inline — the direct entry (tests); the worker uses the steps
    separately (`create_run` enqueues, then the job claims and executes). Consent-gated.
    """
    async with scoped_transaction(engine, owner_user_id) as conn:
        profile_id = await profiles_repo.get_or_create_self_profile(conn, owner_user_id)
        run_id = await runs_repo.insert_run_v2(
            conn, profile_id, run_type="attack", status="queued", engine_version=ENGINE_VERSION
        )
    run = await claim_run(engine, run_id, owner_user_id, optional=("art9_inference",))
    if run is None:
        raise RunStoppedError
    await execute_attack_run(
        run,
        gateway,
        embedder,
        pii_detector,
        geocoder,
        master_key=master_key,
        n_runs=n_runs,
        temperature=temperature,
        judge=judge,
    )
    return run_id
