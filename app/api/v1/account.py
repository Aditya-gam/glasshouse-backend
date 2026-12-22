"""Account endpoints — data-subject rights + consent.

The account read, consent grant/revoke (W1), erasure (W3 — synchronous, 204, D5), the data export
(W5 — a run with an owner-only expiring download, D2) and the retention setting (W4). Each consent
change, erasure and export writes an audit event.
"""

from collections.abc import AsyncIterator
from typing import Annotated, cast
from uuid import UUID

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.api.deps import (
    find_current_user,
    get_app_engine,
    get_arq_pool,
    get_current_user,
    get_master_key,
    get_object_store,
    get_owner_engine,
    get_scoped_session,
)
from app.api.errors import NotFound
from app.api.v1.schemas import (
    AccountRead,
    ConnectedAccountRead,
    ConsentGrant,
    ConsentPurpose,
    ConsentRead,
    ConsentState,
    Problem,
    Retention,
    RetentionUpdate,
    RunAccepted,
)
from app.core.config import get_consent_settings
from app.repositories import connected_accounts as connected_accounts_repo
from app.repositories import consents as consents_repo
from app.repositories import users as users_repo
from app.services import consent as consent_service
from app.services import export as export_service
from app.services.erasure import erase_user
from app.storage.base import ObjectStore

router = APIRouter(prefix="/v1/account", tags=["account"])

_CHUNK_BYTES = 64 * 1024
# A grant whose policy_version is not the current one is refused.
_PROBLEM = {"model": Problem, "content": {"application/problem+json": {}}}

# scope="function" commits BEFORE the response is sent. The default ("request") commits after it, so
# a client could hold a 204 for a revoke that is not in force yet, or that then fails to commit.
_ScopedSession = Annotated[AsyncConnection, Depends(get_scoped_session, scope="function")]


def _consent_state(consent: consents_repo.ActiveConsent | None) -> ConsentState:
    if consent is None:
        return ConsentState(granted=False)
    return ConsentState(
        granted=True, policy_version=consent.policy_version, granted_at=consent.granted_at
    )


async def _read_account(conn: AsyncConnection, user_id: UUID) -> AccountRead:
    retention = await users_repo.get_retention(conn, user_id)
    if retention is None:
        raise NotFound("account not found")  # deleted after the token was checked
    active = {c.purpose: c for c in await consents_repo.list_active_consents(conn, user_id)}
    accounts = await connected_accounts_repo.list_connected_accounts(conn, user_id)
    return AccountRead(
        consents=ConsentRead(
            self_audit=_consent_state(active.get("self_audit")),
            art9_inference=_consent_state(active.get("art9_inference")),
            decoy=_consent_state(active.get("decoy")),
        ),
        retention=cast(Retention, retention),  # held to these values by a CHECK
        connected_accounts=[
            ConnectedAccountRead(id=a.id, platform=a.platform, status=a.status) for a in accounts
        ],
        current_policy_version=get_consent_settings().current_policy_version,
    )


@router.get("")
async def get_account(
    user_id: Annotated[UUID, Depends(get_current_user)], conn: _ScopedSession
) -> AccountRead:
    """Consents (one state per purpose) + retention setting + linked accounts."""
    return await _read_account(conn, user_id)


@router.post("/consents", responses={status.HTTP_409_CONFLICT: _PROBLEM})
async def grant_consent(
    body: ConsentGrant,
    user_id: Annotated[UUID, Depends(get_current_user)],
    conn: _ScopedSession,
) -> AccountRead:
    """Grant one consent purpose for the current policy version; returns the updated account.

    409 if `body.policy_version` is not the account's `current_policy_version` (a grant made against
    a stale screen), so the consent records the exact text the user agreed to. Audit event (W1).
    """
    await consent_service.grant_consent(
        conn, user_id, body.purpose, policy_version=body.policy_version
    )
    return await _read_account(conn, user_id)


@router.delete("/consents/{purpose}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_consent(
    purpose: ConsentPurpose,
    user_id: Annotated[UUID, Depends(get_current_user)],
    conn: _ScopedSession,
) -> None:
    """Revoke one consent purpose (immediate; stops processing, does not delete data)."""
    await consent_service.revoke_consent(conn, user_id, purpose)


@router.put("/retention")
async def set_retention(
    body: RetentionUpdate,
    user_id: Annotated[UUID, Depends(get_current_user)],
    conn: _ScopedSession,
) -> AccountRead:
    """Set the retention window (`retain` | `discard`); returns the updated account.

    `discard` is saved but not applied yet: for now content is deleted when its retention window
    ends, whichever is chosen, so a client must not present it as active.
    """
    await users_repo.set_retention(conn, user_id, body.retention)
    return await _read_account(conn, user_id)


@router.post("/export", status_code=status.HTTP_202_ACCEPTED)
async def export_account(
    user_id: Annotated[UUID, Depends(get_current_user)],
    engine: Annotated[AsyncEngine, Depends(get_app_engine)],
    pool: Annotated[ArqRedis, Depends(get_arq_pool)],
) -> RunAccepted:
    """DSAR export → an `export` run (202 + run_id); poll it, then GET the download below."""
    run_id, run_status = await export_service.request_export(engine, user_id)
    # Only after that commit: a worker that picks the job up first would find no run and drop it.
    try:
        await pool.enqueue_job("export_run", str(run_id), str(user_id), _job_id=f"export:{run_id}")
    except (RedisError, OSError) as exc:  # the run stays queued; the next request enqueues it again
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="queue unavailable"
        ) from exc
    return RunAccepted(run_id=run_id, status=run_status)


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), _CHUNK_BYTES):
        yield data[start : start + _CHUNK_BYTES]


@router.get(
    "/export/{run_id}",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "the encrypted export bundle (owner only; expires)",
            "content": {"application/octet-stream": {}},
        }
    },
)
async def download_export(
    run_id: UUID,
    user_id: Annotated[UUID, Depends(get_current_user)],
    conn: _ScopedSession,
    store: Annotated[ObjectStore, Depends(get_object_store)],
    master_key: Annotated[str, Depends(get_master_key)],
) -> StreamingResponse:
    """Owner-only, expiring download of a finished export run's bundle; 404 otherwise."""
    # Read in full before the first byte is sent: AES-GCM proves the bundle intact only at its end.
    bundle = await export_service.open_bundle(
        conn, store, run_id=run_id, user_id=user_id, master_key=master_key
    )
    if bundle is None:
        raise NotFound("export not found")
    return StreamingResponse(
        _chunks(bundle),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": 'attachment; filename="glasshouse-export.zip"',
            "Content-Length": str(len(bundle)),
            "Cache-Control": "no-store",
        },
    )


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def erase_account(
    user_id: Annotated[UUID | None, Depends(find_current_user)],
    engine: Annotated[AsyncEngine, Depends(get_owner_engine)],
    store: Annotated[ObjectStore, Depends(get_object_store)],
) -> None:
    """Erasure — synchronous crypto-shred + cascade + object deletion; 204 when done (D5).

    The user id comes from the verified token only. The frontend deletes the Clerk identity after.
    """
    # No row for a valid token: already erased. A client that lost the first 204 needs this one to
    # go on and delete the Clerk identity.
    if user_id is not None:
        await erase_user(engine, store, user_id)
