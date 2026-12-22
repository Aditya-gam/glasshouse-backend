"""The reads behind a user's data export (W5) — every column that leaves the system is named here.

Kept in one module, although each table has its own repository, because the export has to be checked
as a whole: what it includes, what it leaves out, and the special-category rule are all in view.
Never selected: keys and tokens (`*_token_ct`, `wrapped_*`), the dedupe HMAC, the embedding, and raw
model confidence: a candidate's `raw_confidence`, `confidence_source` and `agreement`, and a
remediation's `confidence_*` and `ci_*`, which hold the adversary's own number despite their use as
a reliability elsewhere.

Every query is scoped twice, by RLS and by the explicit user id. Special-category (Art. 9) values
are decrypted only when `art9` is true and are NULL at the SQL source otherwise. So is everything
the model wrote to explain itself, for every attribute: one pass infers all of them together, so the
reasoning for a location can name a birthplace, and `reasoning_reveals_art9` can't be used to tell
(nothing sets it). A `*_withheld` flag shows the user that something was held back. Item text is the
user's own post and is never withheld, the rule the attribution read already follows.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

from sqlalchemy import TextClause, text
from sqlalchemy.ext.asyncio import AsyncConnection

Row = dict[str, Any]
_ITEMS_PER_PAGE = 1000


async def _rows(conn: AsyncConnection, statement: TextClause, **params: object) -> list[Row]:
    result = await conn.execute(statement, params)
    return [dict(row) for row in result.mappings()]


async def list_connected_accounts(conn: AsyncConnection, user_id: UUID) -> list[Row]:
    """Linked platforms and the scopes granted, never the tokens."""
    return await _rows(
        conn,
        text(
            "SELECT id, platform, scopes, status, created_at FROM connected_accounts "
            "WHERE user_id = :user_id ORDER BY created_at, id"
        ),
        user_id=user_id,
    )


async def list_consent_history(conn: AsyncConnection, user_id: UUID) -> list[Row]:
    """Every consent ever given, including the revoked and superseded ones."""
    return await _rows(
        conn,
        text(
            "SELECT purpose, special_category, policy_version, granted_at, revoked_at "
            "FROM consents WHERE user_id = :user_id ORDER BY granted_at, id"
        ),
        user_id=user_id,
    )


async def list_imports(conn: AsyncConnection, user_id: UUID) -> list[Row]:
    return await _rows(
        conn,
        text(
            "SELECT s.id, s.platform, s.method, s.run_id, s.kept_count, s.dropped_count, "
            "  s.created_at FROM import_sources s "
            "JOIN profiles p ON p.id = s.profile_id AND p.user_id = :user_id "
            "ORDER BY s.created_at, s.id"
        ),
        user_id=user_id,
    )


async def list_runs(conn: AsyncConnection, user_id: UUID) -> list[Row]:
    return await _rows(
        conn,
        text(
            "SELECT r.id, r.type, CAST(r.status AS text) AS status, r.engine_version, "
            "  r.created_at, r.finished_at FROM runs r "
            "JOIN profiles p ON p.id = r.profile_id AND p.user_id = :user_id "
            "ORDER BY r.created_at, r.id"
        ),
        user_id=user_id,
    )


async def stream_items(
    conn: AsyncConnection, user_id: UUID, master_key: str
) -> AsyncIterator[list[Row]]:
    """The user's stored posts, decrypted, a page at a time: an account can hold any number.

    One server-side cursor, not one query per page, so the sort runs once and each post is decrypted
    only when its page is read.
    """
    result = await conn.stream(
        text(
            "SELECT i.id, i.import_source_id AS import_id, s.platform, i.posted_at, "
            "  i.original_tz AS original_time_zone, i.created_at AS stored_at, i.expires_at, "
            "  decrypt_field(app_user_id(), i.text_ct, :mk) AS text "
            "FROM items i LEFT JOIN import_sources s ON s.id = i.import_source_id "
            "WHERE i.owner_user_id = :user_id "
            "ORDER BY COALESCE(i.posted_at, i.created_at), i.id"
        ),
        {"user_id": user_id, "mk": master_key},
        execution_options={"yield_per": _ITEMS_PER_PAGE},
    )
    # The size again: a mapping result ignores `yield_per` and would return every row at once.
    async for page in result.mappings().partitions(_ITEMS_PER_PAGE):
        yield [dict(row) for row in page]


async def list_inferences(
    conn: AsyncConnection, user_id: UUID, master_key: str, *, art9: bool
) -> list[Row]:
    return await _rows(
        conn,
        text(
            "SELECT i.id, i.run_id, i.attribute_code AS attribute, a.label, i.modality, i.status, "
            "  i.engine_version, i.created_at, "
            "  a.is_art9 AND NOT CAST(:art9 AS boolean) AS special_category_withheld, "
            "  NOT CAST(:art9 AS boolean) AS explanation_withheld, "
            "  CASE WHEN CAST(:art9 AS boolean) AND i.reasoning_ct IS NOT NULL "
            "       THEN decrypt_field(app_user_id(), i.reasoning_ct, :mk) END AS reasoning "
            "FROM inferences i JOIN attributes a ON a.code = i.attribute_code "
            "JOIN profiles p ON p.id = i.profile_id AND p.user_id = :user_id "
            "ORDER BY i.created_at, i.id"
        ),
        user_id=user_id,
        mk=master_key,
        art9=art9,
    )


async def list_candidates(
    conn: AsyncConnection, user_id: UUID, master_key: str, *, art9: bool
) -> list[Row]:
    """Ranked candidates with the calibrated reliability and the user's own answer.

    A withheld value takes its answer with it: "confirmed" would vouch for a value not shown.
    """
    return await _rows(
        conn,
        text(
            "SELECT c.inference_id, c.id, c.rank, "
            "  CASE WHEN m.withheld THEN NULL "
            "       WHEN c.value_ct IS NOT NULL "
            "         THEN CAST(decrypt_field(app_user_id(), c.value_ct, :mk) AS jsonb) "
            "       ELSE c.value END AS value, "
            "  CAST(c.calibrated_reliability AS float8) AS calibrated_reliability, "
            "  CASE WHEN m.withheld THEN NULL ELSE f.confirmed END AS confirmed "
            "FROM inference_candidates c "
            "JOIN inferences i ON i.id = c.inference_id "
            "JOIN profiles p ON p.id = i.profile_id AND p.user_id = :user_id "
            "JOIN attributes a ON a.code = i.attribute_code "
            "LEFT JOIN inference_feedback f "
            "  ON f.inference_id = c.inference_id AND f.candidate_id = c.id "
            # value_ct is set exactly when a candidate is Art. 9; either signal is enough.
            "CROSS JOIN LATERAL (SELECT (a.is_art9 OR c.value_ct IS NOT NULL) "
            "                           AND NOT CAST(:art9 AS boolean) AS withheld) m "
            "ORDER BY c.inference_id, c.rank"
        ),
        user_id=user_id,
        mk=master_key,
        art9=art9,
    )


async def list_evidence(
    conn: AsyncConnection, user_id: UUID, master_key: str, *, art9: bool
) -> list[Row]:
    """What each candidate rests on: the cited post, the quote and the explanation.

    Without `art9`, evidence for a special-category value is left out entirely, not masked: naming
    the post that gave the value away would let a reader work it out from the post, which is in the
    same bundle.
    """
    return await _rows(
        conn,
        text(
            "SELECT c.inference_id, e.candidate_id, e.ref_type, e.ref_id, e.modality, e.span, "
            "  e.region, "
            "  CASE WHEN CAST(:art9 AS boolean) AND e.rationale_ct IS NOT NULL "
            "       THEN decrypt_field(app_user_id(), e.rationale_ct, :mk) END AS rationale, "
            "  CAST(e.proxy_score AS float8) AS proxy_score, "
            "  CAST(e.citation_frequency AS float8) AS citation_frequency, "
            "  CAST(e.marginal_effect AS float8) AS marginal_effect "
            "FROM inference_evidence e "
            "JOIN inference_candidates c ON c.id = e.candidate_id "
            "JOIN inferences i ON i.id = c.inference_id "
            "JOIN profiles p ON p.id = i.profile_id AND p.user_id = :user_id "
            "JOIN attributes a ON a.code = i.attribute_code "
            "WHERE CAST(:art9 AS boolean) OR NOT (a.is_art9 OR c.value_ct IS NOT NULL) "
            "ORDER BY c.inference_id, c.rank, e.id"
        ),
        user_id=user_id,
        mk=master_key,
        art9=art9,
    )


async def list_remediations(
    conn: AsyncConnection, user_id: UUID, master_key: str, *, art9: bool
) -> list[Row]:
    """Suggested edits, and whether each one stopped the value from being recovered."""
    return await _rows(
        conn,
        text(
            "SELECT r.id, r.inference_id, r.run_id, i.attribute_code AS attribute, r.action, "
            "  r.option_key AS option, r.is_decoy, r.created_at, "
            "  m.withheld AS special_category_withheld, "
            "  CASE WHEN m.withheld OR r.edited_text_ct IS NULL THEN NULL "
            "       ELSE decrypt_field(app_user_id(), r.edited_text_ct, :mk) END AS edited_text, "
            "  CASE WHEN m.withheld THEN NULL ELSE r.span_changes END AS changes, "
            "  CASE WHEN m.withheld THEN NULL ELSE r.misled_value END AS decoy_value, "
            "  r.significant, r.value_recovery_before AS value_recovered_before, "
            "  r.value_recovery_after AS value_recovered_after, r.utility_score AS utility "
            "FROM remediations r "
            "JOIN profiles p ON p.id = r.profile_id AND p.user_id = :user_id "
            "JOIN inferences i ON i.id = r.inference_id "
            "JOIN attributes a ON a.code = i.attribute_code "
            "CROSS JOIN LATERAL "
            "  (SELECT a.is_art9 AND NOT CAST(:art9 AS boolean) AS withheld) m "
            "ORDER BY r.created_at, r.id"
        ),
        user_id=user_id,
        mk=master_key,
        art9=art9,
    )
