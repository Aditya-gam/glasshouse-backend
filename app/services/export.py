"""The user's data export (W5; services-export.md; GDPR Arts. 15 and 20).

**Which consent an export needs: none.** "No run without consent" governs running the audit on
someone's data. An export runs no model and sends nothing to a processor; it answers a right the
user holds whether or not they ever consented, and most of all after they withdraw. Requiring
`self_audit` would make withdrawing consent cost the user their own data. What gates it is identity:
the verified user, their own rows, nothing else.

Special-category (Art. 9) values are the exception, by decision (write-paths section 5, rule 6):
included only while `art9_inference` consent is active. It is checked when the bundle is built and
again at each download, so a revoke also closes a bundle that was built before it.

The bundle is stored encrypted under its own key, wrapped by the user's DEK (write-paths D1), and
expires. Nothing here logs content.
"""

import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.db.crypto import ensure_user_dek
from app.db.rls import set_rls_context
from app.domain.export_bundle import EXPORT_VERSION, ExportData, build_bundle
from app.repositories import export_bundles as bundles_repo
from app.repositories import export_data as data_repo
from app.repositories import profiles as profiles_repo
from app.repositories import runs as runs_repo
from app.repositories import users as users_repo
from app.repositories.audit_log import write_audit_event
from app.services.consent import has_special_category_consent
from app.services.objects import (
    ObjectUnrecoverable,
    StoredObject,
    delete_object,
    get_object,
    put_object,
)
from app.storage.base import ObjectNotFound, ObjectStore

logger = logging.getLogger(__name__)

_OBJECT_PREFIX = "exports"


async def request_export(engine: AsyncEngine, user_id: UUID) -> tuple[UUID, str]:
    """The user's pending export run as (id, status), created if there is none.

    Committed when this returns, so the caller can enqueue it.

    Reusing a pending run makes a repeated request harmless. It also recovers a run whose job was
    lost, because the caller enqueues again under the same job id.
    """
    async with engine.begin() as conn:
        await set_rls_context(conn, user_id)
        profile_id = await profiles_repo.get_or_create_self_profile(conn, user_id)
        pending = await runs_repo.get_active_run(conn, profile_id, run_type="export")
        if pending is not None:
            return pending.id, pending.status
        run_id = await runs_repo.insert_run_v2(
            conn, profile_id, run_type="export", status="queued", engine_version=EXPORT_VERSION
        )
        return run_id, "queued"


async def _collect(
    conn: AsyncConnection,
    user_id: UUID,
    identity: users_repo.AccountIdentity,
    master_key: str,
    *,
    art9: bool,
) -> ExportData:
    return ExportData(
        account={
            "user_id": user_id,
            "email": identity.email,
            "sign_in_id": identity.clerk_user_id,
            "created_at": identity.created_at,
            "settings": {"retention": await users_repo.get_retention(conn, user_id)},
            "connected_accounts": await data_repo.list_connected_accounts(conn, user_id),
            "consent_history": await data_repo.list_consent_history(conn, user_id),
        },
        imports=await data_repo.list_imports(conn, user_id),
        items=await data_repo.list_items(conn, user_id, master_key),
        inferences=await data_repo.list_inferences(conn, user_id, master_key, art9=art9),
        candidates=await data_repo.list_candidates(conn, user_id, master_key, art9=art9),
        evidence=await data_repo.list_evidence(conn, user_id, master_key, art9=art9),
        remediations=await data_repo.list_remediations(conn, user_id, master_key, art9=art9),
        runs=await data_repo.list_runs(conn, user_id),
        includes_special_category=art9,
    )


async def execute_export_run(
    conn: AsyncConnection,
    owner_engine: AsyncEngine,
    store: ObjectStore,
    *,
    run_id: UUID,
    user_id: UUID,
    master_key: str,
    ttl_hours: int,
) -> None:
    """Build, encrypt and store the bundle for a queued run; a no-op if it can't be claimed.

    `conn` is an app-role connection with no open transaction. The owner engine does the two things
    the app role may not: read the user's own `users` row, and create their data key if they never
    stored anything (an export is their right all the same, and the bundle has to be encrypted).

    The run's status, the audit event and the bundle row commit together. If they don't, the object
    is deleted again; should that fail too, it stays unreadable, since its key was never saved.
    """
    async with owner_engine.begin() as owner_conn:
        identity = await users_repo.get_account_identity(owner_conn, user_id)
        if identity is None:
            return  # erased before pickup; the run went with the account
        await ensure_user_dek(owner_conn, user_id, master_key)

    stored: StoredObject | None = None
    try:
        async with conn.begin():
            await set_rls_context(conn, user_id)
            if not await runs_repo.set_run_status_where(
                conn, run_id, "running", allowed_from=("queued",)
            ):
                return  # canceled before pickup, or already done
            art9 = await has_special_category_consent(conn)
            data = await _collect(conn, user_id, identity, master_key, art9=art9)
            await write_audit_event(conn, "export", data.counts())
            await runs_repo.set_run_status_where(
                conn, run_id, "succeeded", allowed_from=("running",), finished=True
            )
            stored = await put_object(
                conn,
                store,
                owner_user_id=user_id,
                data=build_bundle(data, generated_at=datetime.now(UTC)),
                master_key=master_key,
                prefix=_OBJECT_PREFIX,
            )
            await bundles_repo.insert_bundle(
                conn,
                run_id=run_id,
                owner_user_id=user_id,
                object_ref=stored.key_path,
                wrapped_key=stored.wrapped_key,
                includes_special_category=art9,
                ttl_hours=ttl_hours,
            )
    except Exception:
        if stored is not None:
            await delete_object(store, key_path=stored.key_path)
        raise


async def open_bundle(
    conn: AsyncConnection, store: ObjectStore, *, run_id: UUID, user_id: UUID, master_key: str
) -> bytes | None:
    """The decrypted bundle, or None when there is nothing this user may download for `run_id`.

    None covers every refusal alike: no such run, another user's, not finished, expired, purged, or
    holding special-category values the user no longer consents to.
    """
    bundle = await bundles_repo.get_unexpired_bundle(conn, run_id, user_id)
    if bundle is None:
        return None
    if bundle.includes_special_category and not await has_special_category_consent(conn):
        return None
    try:
        return await get_object(
            conn,
            store,
            key_path=bundle.object_ref,
            wrapped_key=bundle.wrapped_key,
            master_key=master_key,
        )
    except (ObjectNotFound, ObjectUnrecoverable):  # purged or erased between the two reads
        return None


async def purge_expired_bundles(owner_engine: AsyncEngine, store: ObjectStore) -> int:
    """Delete every expired bundle, the object before its row; returns how many went.

    In that order a failure leaves the row behind, so the next sweep finds the bundle again. One
    failure doesn't stop the rest.
    """
    async with owner_engine.begin() as conn:
        expired = await bundles_repo.list_expired_bundles(conn)
    purged = 0
    for bundle in expired:
        try:
            await delete_object(store, key_path=bundle.object_ref)
            async with owner_engine.begin() as conn:
                await bundles_repo.delete_bundle(conn, bundle.run_id)
        except Exception as exc:
            logger.error("export %s not purged: %s", bundle.run_id, type(exc).__name__)
        else:
            purged += 1
    return purged
