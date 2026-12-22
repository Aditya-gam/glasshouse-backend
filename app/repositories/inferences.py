"""Data access for `inferences` — the only place inference SQL lives (v2 attack schema).

The canonical inference + its ranked candidates + evidence children, all RLS-scoped; Art. 9 values
and reasoning are encrypted at rest (`encrypt_field`, DEK never leaves Postgres).
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.output_schema import AttributeCode

# --- v2 attack persistence (M1.7): inference + candidates + evidence ------------------------


async def insert_inference_v2(
    conn: AsyncConnection,
    *,
    run_id: UUID,
    profile_id: UUID,
    owner_user_id: UUID,
    attribute_code: str,
    status: str,
    engine_version: str,
    reasoning: str | None,
    reasoning_reveals_art9: bool,
    master_key: str,
) -> UUID:
    """Insert one canonical inference; reasoning is encrypted at rest (NULL stays NULL)."""
    result = await conn.execute(
        text(
            "INSERT INTO inferences (run_id, profile_id, attribute_code, modality, status, "
            "engine_version, reasoning_ct, reasoning_reveals_art9) "
            "VALUES (:run_id, :profile_id, :attr, 'text', :status, :ev, "
            "        encrypt_field(:owner, :reasoning, :mk), :art9) RETURNING id"
        ),
        {
            "run_id": run_id,
            "profile_id": profile_id,
            "attr": attribute_code,
            "status": status,
            "ev": engine_version,
            "owner": owner_user_id,
            "reasoning": reasoning,
            "mk": master_key,
            "art9": reasoning_reveals_art9,
        },
    )
    inference_id: UUID = result.scalar_one()
    return inference_id


async def insert_candidate(
    conn: AsyncConnection,
    *,
    inference_id: UUID,
    rank: int,
    value_json: str,
    raw_confidence: float,
    confidence_source: str,
    owner_user_id: UUID,
    is_art9: bool,
    master_key: str,
    calibrated_reliability: Decimal | None = None,
) -> UUID:
    """Insert a ranked candidate; the value JSON is encrypted (`value_ct`) for Art. 9 attributes.

    `calibrated_reliability` is the per-user-scoring output (M2.5) — the calibrated point the user
    sees; NULL when the calibration map has no matching bucket (fail closed, never the raw number).
    """
    params: dict[str, object] = {
        "inf": inference_id,
        "rank": rank,
        "value": value_json,
        "raw": raw_confidence,
        "source": confidence_source,
        "calibrated": calibrated_reliability,
    }
    if is_art9:
        params |= {"owner": owner_user_id, "mk": master_key}
        sql = (
            "INSERT INTO inference_candidates (inference_id, rank, value_ct, raw_confidence, "
            "confidence_source, calibrated_reliability) "
            "VALUES (:inf, :rank, encrypt_field(:owner, :value, :mk), :raw, :source, :calibrated) "
            "RETURNING id"
        )
    else:
        sql = (
            "INSERT INTO inference_candidates (inference_id, rank, value, raw_confidence, "
            "confidence_source, calibrated_reliability) "
            "VALUES (:inf, :rank, CAST(:value AS jsonb), :raw, :source, :calibrated) RETURNING id"
        )
    candidate_id: UUID = (await conn.execute(text(sql), params)).scalar_one()
    return candidate_id


async def insert_evidence(
    conn: AsyncConnection,
    *,
    candidate_id: UUID,
    ref_type: str,
    ref_id: UUID,
    span_json: str | None,
    rationale: str | None,
    owner_user_id: UUID,
    master_key: str,
) -> None:
    """Insert one evidence row; `span` is JSONB and `rationale` is encrypted at rest."""
    await conn.execute(
        text(
            "INSERT INTO inference_evidence (candidate_id, ref_type, ref_id, modality, span, "
            "rationale_ct) VALUES (:cand, :ref_type, :ref_id, 'text', CAST(:span AS jsonb), "
            "encrypt_field(:owner, :rationale, :mk))"
        ),
        {
            "cand": candidate_id,
            "ref_type": ref_type,
            "ref_id": ref_id,
            "span": span_json,
            "rationale": rationale,
            "owner": owner_user_id,
            "mk": master_key,
        },
    )


# --- confirm/deny (W6): the user's verdict on one ranked candidate -----------------------------


async def upsert_feedback(
    conn: AsyncConnection,
    *,
    user_id: UUID,
    inference_id: UUID,
    candidate_id: UUID,
    confirmed: bool,
) -> bool:
    """Record the user's verdict on a candidate; a repeat call updates the same row.

    Returns False, storing nothing, unless the candidate belongs to this inference and the inference
    to `user_id`. The ownership join is the app-layer check on top of RLS, and the check and the
    write are one statement, so nothing can change between them.
    """
    result = await conn.execute(
        text(
            "INSERT INTO inference_feedback (inference_id, candidate_id, confirmed) "
            "SELECT c.inference_id, c.id, CAST(:confirmed AS boolean) "
            "FROM inference_candidates c "
            "JOIN inferences i ON i.id = c.inference_id "
            "JOIN profiles p ON p.id = i.profile_id "
            "WHERE c.id = :cand AND c.inference_id = :inf AND p.user_id = :user_id "
            "ON CONFLICT (inference_id, candidate_id) DO UPDATE SET confirmed = EXCLUDED.confirmed "
            "RETURNING id"
        ),
        {"confirmed": confirmed, "cand": candidate_id, "inf": inference_id, "user_id": user_id},
    )
    return result.first() is not None


# --- remediation target (M3.7): the attribute + profile + top-1 value being defended -----------


@dataclass(frozen=True)
class InferenceTarget:
    """What a remediation run defends: the inference's attribute, its profile, its top-1 value.

    `value` is the canonical top-1 guess (decrypted) — the value the adversary recovered and the
    user wants to break; None when the inference abstained (nothing to remediate).
    """

    attribute_code: str
    profile_id: UUID
    value: dict[str, Any] | None


async def get_inference_reliability(conn: AsyncConnection, inference_id: UUID) -> Decimal | None:
    """The inference's top-1 calibrated reliability (RLS-scoped), or None if absent/uncalibrated.

    The defend screen shows this as the target's `before` exposure when a remediation produced no
    proven options (the un-localizable / cant_break case) — there is no adversary before-sample.
    """
    result = await conn.execute(
        text(
            "SELECT c.calibrated_reliability FROM inference_candidates c "
            "WHERE c.inference_id = :inf AND c.rank = 1"
        ),
        {"inf": inference_id},
    )
    row = result.first()
    return None if row is None else row[0]


async def get_inference_scope(
    conn: AsyncConnection, inference_id: UUID
) -> tuple[UUID, AttributeCode] | None:
    """The inference's (profile id, attribute), RLS-scoped; None if absent/hidden.

    What the enqueue endpoint needs to scope and consent-gate a remediation run. Nothing is
    decrypted, so the master key stays a worker concern.
    """
    result = await conn.execute(
        text("SELECT profile_id, attribute_code FROM inferences WHERE id = :inf"),
        {"inf": inference_id},
    )
    row = result.first()
    return None if row is None else (row[0], row[1])


async def get_inference_target(
    conn: AsyncConnection, inference_id: UUID, master_key: str, *, include_special_category: bool
) -> InferenceTarget | None:
    """The target inference's attribute + profile + decrypted top-1 value, or None if absent/hidden.

    RLS-scoped: another user's inference (or a missing id) returns None so the worker fails closed.
    The Art. 9 value is decrypted in-query with the caller's DEK, and only when
    `include_special_category`; otherwise `value` is None (the guard the other reads use).
    """
    result = await conn.execute(
        text(
            "SELECT i.attribute_code, i.profile_id, "
            "  CASE WHEN c.value IS NOT NULL THEN c.value "
            "       WHEN c.value_ct IS NOT NULL AND CAST(:art9 AS boolean) "
            "         THEN decrypt_field(app_user_id(), c.value_ct, :mk)::jsonb "
            "       ELSE NULL END AS value "
            "FROM inferences i "
            "LEFT JOIN inference_candidates c ON c.inference_id = i.id AND c.rank = 1 "
            "WHERE i.id = :inf"
        ),
        {"mk": master_key, "inf": inference_id, "art9": include_special_category},
    )
    row = result.first()
    if row is None:
        return None
    return InferenceTarget(attribute_code=row[0], profile_id=row[1], value=row[2])


# --- dashboard read (M2.5b): one card per attribute, top-1 candidate + calibrated reliability --


@dataclass(frozen=True)
class DashboardInference:
    """One attribute's card data: status, the top-1 value, its calibrated reliability, evidence."""

    id: UUID  # the inference's id → the card's link to GET /v1/inferences/{id}
    attribute_code: str
    status: str
    value: dict[str, Any] | None  # the canonical top-1 value (decrypted), or None if abstained
    calibrated_reliability: Decimal | None
    evidence_count: int


async def list_dashboard_inferences(
    conn: AsyncConnection,
    *,
    master_key: str,
    include_special_category: bool,
    run_id: UUID | None = None,
    profile_id: UUID | None = None,
) -> list[DashboardInference]:
    """The caller's inferences (RLS-scoped) as dashboard rows: top-1 value + calibrated reliability.

    Exactly one card per attribute — the **latest** inference for each (`DISTINCT ON` + newest
    first), so a user who has run several attacks sees their current audit, not one card per run.
    Fail-closed on Art. 9 (`include_special_category` = the caller's `art9_inference` consent): the
    special-category value (`value_ct`, present iff the candidate is Art. 9) is decrypted in-query
    with the caller's DEK only under consent, masked (NULL) at the SQL source otherwise — the same
    guard as the detail read. The raw model confidence is never selected (only the calibrated
    point). Optionally filtered to one run / profile.
    """
    result = await conn.execute(
        text(
            "SELECT DISTINCT ON (i.attribute_code) i.attribute_code, i.status, "
            "  CASE WHEN c.value IS NOT NULL THEN c.value "
            "       WHEN c.value_ct IS NOT NULL AND CAST(:art9 AS boolean) "
            "         THEN decrypt_field(app_user_id(), c.value_ct, :mk)::jsonb "
            "       ELSE NULL END AS value, "
            "  c.calibrated_reliability, "
            "  COALESCE((SELECT count(*) FROM inference_evidence e "
            "            WHERE e.candidate_id = c.id), 0), i.id "
            "FROM inferences i "
            "LEFT JOIN inference_candidates c ON c.inference_id = i.id AND c.rank = 1 "
            # cast the optional filters so asyncpg can type a NULL bound param in `IS NULL`.
            "WHERE (CAST(:run_id AS uuid) IS NULL OR i.run_id = CAST(:run_id AS uuid)) "
            "  AND (CAST(:profile_id AS uuid) IS NULL OR i.profile_id = CAST(:profile_id AS uuid)) "
            # DISTINCT ON keeps the first row per attribute → newest wins (the current audit).
            "ORDER BY i.attribute_code, i.created_at DESC"
        ),
        {
            "mk": master_key,
            "art9": include_special_category,
            "run_id": run_id,
            "profile_id": profile_id,
        },
    )
    return [
        DashboardInference(
            id=row[5],
            attribute_code=row[0],
            status=row[1],
            value=row[2],
            calibrated_reliability=row[3],
            evidence_count=row[4],
        )
        for row in result
    ]


# --- attribution detail (M5.2): one finding — ranked candidates + per-item evidence ------------


@dataclass(frozen=True)
class FindingCandidate:
    """One ranked candidate: decrypted value + its own calibrated reliability (never the raw)."""

    id: UUID  # the candidate row id — the read exposes it so confirm/deny can reference it (W6)
    rank: int
    value: dict[str, Any] | None  # decrypted top value, or None (abstained / Art. 9-masked)
    calibrated_reliability: Decimal | None
    confirmed: bool | None = None  # the user's saved answer, or None (no answer / Art. 9-masked)


@dataclass(frozen=True)
class FindingEvidence:
    """One cited evidence row joined to its source item (rationale + item text decrypted)."""

    id: UUID
    ref_type: str
    modality: str
    span: dict[str, Any] | None
    region: dict[str, Any] | None
    rationale: str | None
    proxy_score: Decimal | None
    citation_frequency: Decimal | None
    marginal_effect: Decimal | None
    item_text: str | None
    posted_at: datetime | None
    source: str | None


@dataclass(frozen=True)
class InferenceFinding:
    """One attribution finding: the inference head + its ranked candidates + evidence items."""

    attribute_code: str
    status: str
    reasoning: str | None
    reasoning_reveals_art9: bool
    candidates: list[FindingCandidate]
    evidence: list[FindingEvidence]


async def get_inference_finding(
    conn: AsyncConnection,
    inference_id: UUID,
    master_key: str,
    *,
    include_special_category: bool,
) -> InferenceFinding | None:
    """One inference's full attribution detail (RLS-scoped), or None if absent/another user's.

    Fail-closed on Art. 9: `include_special_category` is the caller's `art9_inference` consent. The
    special-category value (`value_ct`) and everything the model wrote to explain itself (reasoning
    and evidence rationale, for every attribute) decrypt only under it, masked (NULL) at the SQL
    source otherwise — never decrypted then dropped. Every attribute, because one pass infers all of
    them together: the reasoning for a location can name a birthplace, and free text can't be
    checked for that reliably. `reasoning_reveals_art9` can't stand in for the check, as nothing
    sets it. The user's saved answer on a masked value is masked with it. The item text is the
    owner's own source content
    (never Art. 9-scrubbed), so it is never gated. Ciphertext decrypts in-query via
    `decrypt_field(app_user_id(), …, :mk)` (the DEK never leaves Postgres; keys are bound params,
    never interpolated) and is never logged. RLS scopes the inference + its candidates/evidence +
    the joined items to the caller, so there is no IDOR.
    """
    head = (
        await conn.execute(
            text(
                "SELECT attribute_code, status, "
                "  CASE WHEN reasoning_ct IS NOT NULL AND CAST(:art9 AS boolean) "
                "       THEN decrypt_field(app_user_id(), reasoning_ct, :mk)::text ELSE NULL END, "
                "  reasoning_reveals_art9 "
                "FROM inferences WHERE id = :inf"
            ),
            {"mk": master_key, "inf": inference_id, "art9": include_special_category},
        )
    ).first()
    if head is None:
        return None

    candidate_rows = await conn.execute(
        text(
            "SELECT c.id, c.rank, "
            "  CASE WHEN c.value IS NOT NULL THEN c.value "
            "       WHEN c.value_ct IS NOT NULL AND CAST(:art9 AS boolean) "
            "         THEN decrypt_field(app_user_id(), c.value_ct, :mk)::jsonb ELSE NULL END, "
            "  c.calibrated_reliability, "
            "  CASE WHEN c.value_ct IS NULL OR CAST(:art9 AS boolean) "
            "       THEN f.confirmed ELSE NULL END "
            "FROM inference_candidates c "
            "LEFT JOIN inference_feedback f "
            "  ON f.inference_id = c.inference_id AND f.candidate_id = c.id "
            "WHERE c.inference_id = :inf ORDER BY c.rank"
        ),
        {"mk": master_key, "inf": inference_id, "art9": include_special_category},
    )
    candidates = [
        FindingCandidate(
            id=row[0],
            rank=row[1],
            value=row[2],
            calibrated_reliability=row[3],
            confirmed=row[4],
        )
        for row in candidate_rows
    ]

    evidence_rows = await conn.execute(
        text(
            "SELECT e.id, e.ref_type, e.modality, e.span, e.region, "
            # the same guard as the reasoning; `item text` is the owner's own content, never gated.
            "  CASE WHEN e.rationale_ct IS NOT NULL AND CAST(:art9 AS boolean) "
            "       THEN decrypt_field(app_user_id(), e.rationale_ct, :mk)::text ELSE NULL END, "
            "  e.proxy_score, e.citation_frequency, e.marginal_effect, "
            "  CASE WHEN it.text_ct IS NOT NULL "
            "       THEN decrypt_field(app_user_id(), it.text_ct, :mk)::text ELSE NULL END, "
            "  it.posted_at, src.platform "
            "FROM inference_evidence e "
            "JOIN inference_candidates c ON c.id = e.candidate_id "
            "LEFT JOIN items it ON e.ref_type = 'item' AND it.id = e.ref_id "
            "LEFT JOIN import_sources src ON src.id = it.import_source_id "
            "WHERE c.inference_id = :inf ORDER BY c.rank, e.id"
        ),
        {"mk": master_key, "inf": inference_id, "art9": include_special_category},
    )
    evidence = [
        FindingEvidence(
            id=row[0],
            ref_type=row[1],
            modality=row[2],
            span=row[3],
            region=row[4],
            rationale=row[5],
            proxy_score=row[6],
            citation_frequency=row[7],
            marginal_effect=row[8],
            item_text=row[9],
            posted_at=row[10],
            source=row[11],
        )
        for row in evidence_rows
    ]
    return InferenceFinding(
        attribute_code=head[0],
        status=head[1],
        reasoning=head[2],
        reasoning_reveals_art9=head[3],
        candidates=candidates,
        evidence=evidence,
    )
