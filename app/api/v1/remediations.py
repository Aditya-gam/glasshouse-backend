"""Remediations endpoints — the defend screen's proven, advise-only frontier (M3.8 read).

`GET /v1/remediations/{id}` reads one remediation **run**'s frontier (the id is the `run_id` from
`POST /v1/runs {type:"remediation"}`); `?inference_id=` lists the frontier(s) for an inference, and
synthesizes a `cant_break` result when a run localized nothing. Each option says how often the value
was still found and whether that proves it, the utility, and the original/edited text (the FE
diffs). Reliabilities are calibrated or null: the adversary's raw confidence is never returned.
Advise-only: responses are suggestions + proven deltas; the product never applies them. Not logged.
A special-category (Art. 9) target is readable only under valid `art9_inference` consent; without it
the remediation reads as absent, since the edits alone would reveal what was inferred.
"""

from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.deps import get_current_user, get_scoped_session
from app.api.errors import NotFound
from app.api.v1.remediation_assembly import assemble_cant_break, assemble_remediation
from app.api.v1.schemas import Reliability, RemediationRead
from app.db.crypto import get_master_key
from app.domain.eval_match import render_value
from app.domain.output_schema import AttributeCode, AttributeValue
from app.repositories import calibration as calibration_repo
from app.repositories import inferences as inferences_repo
from app.repositories import items as items_repo
from app.repositories import remediations as remediations_repo
from app.services.consent import has_special_category_consent

router = APIRouter(prefix="/v1/remediations", tags=["remediations"])

_VALUE_ADAPTER: TypeAdapter[AttributeValue] = TypeAdapter(AttributeValue)


def _rendered_value(attribute_code: str, value: dict[str, object]) -> str:
    return render_value(cast(AttributeCode, attribute_code), _VALUE_ADAPTER.validate_python(value))


async def _assemble_run(
    conn: AsyncConnection, run_id: UUID, master_key: str, *, allow_art9: bool
) -> RemediationRead | None:
    """Assemble one run's frontier, or None when it has no options or its target is masked."""
    inference_id = await remediations_repo.get_run_inference_id(conn, run_id)
    if inference_id is None:
        return None
    # the target first: when it is masked, no edit or item text is decrypted at all.
    target = await inferences_repo.get_inference_target(
        conn, inference_id, master_key, include_special_category=allow_art9
    )
    if target is None or target.value is None:
        return None
    rows = await remediations_repo.list_frontier_by_run(conn, run_id, master_key)
    items = await items_repo.list_items_with_text(conn, target.profile_id, master_key)
    item_texts = {str(item.id): item.text for item in items}
    # one run measures every option with one adversary, so any row names the engine.
    calibration = await calibration_repo.get_reliability_by_bucket(
        conn,
        engine_version=rows[0].evaluator_engine_version or "",
        attribute_code=target.attribute_code,
    )
    return assemble_remediation(
        attribute=target.attribute_code,
        value=_rendered_value(target.attribute_code, target.value),
        rows=rows,
        item_texts=item_texts,
        calibration=calibration,
    )


@router.get("/{remediation_id}")
async def get_remediation(
    remediation_id: UUID,
    conn: Annotated[AsyncConnection, Depends(get_scoped_session)],
    user_id: Annotated[UUID, Depends(get_current_user)],
) -> RemediationRead:
    """One remediation run's proven frontier (`remediation_id` = the run id). 404 if absent."""
    result = await _assemble_run(
        conn,
        remediation_id,
        get_master_key(),
        allow_art9=await has_special_category_consent(conn),
    )
    if result is None:
        raise NotFound("remediation not found")
    return result


@router.get("")
async def list_remediations(
    conn: Annotated[AsyncConnection, Depends(get_scoped_session)],
    user_id: Annotated[UUID, Depends(get_current_user)],
    inference_id: UUID | None = None,
) -> list[RemediationRead]:
    """The frontier(s) for `inference_id`, newest first; a `cant_break` result when none localized.

    Without `inference_id` the list is empty for now (a global cursor list lands with M5.2). RLS
    hides another user's inferences, so a foreign id yields an empty list (no IDOR signal).
    """
    if inference_id is None:
        return []
    master_key = get_master_key()
    allow_art9 = await has_special_category_consent(conn)
    run_ids = await remediations_repo.latest_remediation_run_ids(conn, inference_id)
    if run_ids:
        assembled = [
            await _assemble_run(conn, run_id, master_key, allow_art9=allow_art9)
            for run_id in run_ids
        ]
        return [result for result in assembled if result is not None]
    # no proven options persisted → surface the honest cant_break for the (existing) target.
    target = await inferences_repo.get_inference_target(
        conn, inference_id, master_key, include_special_category=allow_art9
    )
    if target is None or target.value is None:
        return []
    reliability = await inferences_repo.get_inference_reliability(conn, inference_id)
    before = (
        Reliability(point=float(reliability), lo=float(reliability), hi=float(reliability))
        if reliability is not None
        else None
    )
    return [
        assemble_cant_break(
            attribute=target.attribute_code,
            value=_rendered_value(target.attribute_code, target.value),
            before=before,
        )
    ]
