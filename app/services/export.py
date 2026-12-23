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

An account can hold any number of posts, and everyone must be able to get theirs. So the posts are
streamed into the archive, and no lock is held while it is built: that can take minutes, and
canceling the run or deleting the account must not wait for it.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.db.crypto import ensure_user_dek
from app.db.rls import scoped_transaction, set_rls_context
from app.domain.export_bundle import EXPORT_VERSION, BundleWriter, ExportData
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
        inferences=await data_repo.list_inferences(conn, user_id, master_key, art9=art9),
        candidates=await data_repo.list_candidates(conn, user_id, master_key, art9=art9),
        evidence=await data_repo.list_evidence(conn, user_id, master_key, art9=art9),
        remediations=await data_repo.list_remediations(conn, user_id, master_key, art9=art9),
        runs=await data_repo.list_runs(conn, user_id),
        includes_special_category=art9,
    )


@dataclass(frozen=True)
class _BuiltBundle:
    archive: bytes
    counts: dict[str, int]
    includes_special_category: bool


async def _build(
    engine: AsyncEngine, user_id: UUID, identity: users_repo.AccountIdentity, master_key: str
) -> _BuiltBundle:
    """Read the user's data and render the archive.

    One read-only snapshot, so the files agree with each other whatever is written meanwhile.
    """
    writer = BundleWriter(datetime.now(UTC))
    items = 0
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        async with conn.begin():
            await set_rls_context(conn, user_id)
            art9 = await has_special_category_consent(conn)
            with writer.content() as add_page:
                async for page in data_repo.stream_items(conn, user_id, master_key):
                    add_page(page)
                    items += len(page)
            data = await _collect(conn, user_id, identity, master_key, art9=art9)
    counts = data.counts(items=items)
    return _BuiltBundle(
        archive=writer.finish(data, counts=counts), counts=counts, includes_special_category=art9
    )


async def execute_export_run(
    engine: AsyncEngine,
    owner_engine: AsyncEngine,
    store: ObjectStore,
    *,
    run_id: UUID,
    user_id: UUID,
    master_key: str,
    ttl_hours: int,
) -> None:
    """Build, encrypt and store the bundle for a run; a no-op if it can't be claimed.

    `engine` is the app role's. The owner engine does the two things that role may not: read the
    user's own `users` row, and create their data key if they never stored anything (an export is
    their right all the same, and the bundle has to be encrypted).

    A bundle must not outlive the content in it. The retention purge expires the bundles that exist
    when it deletes a post; one still being built it can't see, so it sets the run back to `queued`
    in the same transaction. This then can't finish with what it read before, and starts over.
    """
    async with owner_engine.begin() as owner_conn:
        identity = await users_repo.get_account_identity(owner_conn, user_id)
        if identity is None:
            return  # erased before pickup; the run went with the account
        await ensure_user_dek(owner_conn, user_id, master_key)

    while await _claim(engine, run_id, user_id):
        bundle = await _build(engine, user_id, identity, master_key)
        if await _finish(
            engine,
            store,
            bundle,
            run_id=run_id,
            user_id=user_id,
            master_key=master_key,
            ttl_hours=ttl_hours,
        ):
            return


async def _claim(engine: AsyncEngine, run_id: UUID, user_id: UUID) -> bool:
    """Set the run to `running`; False if it was canceled, is done, or went with the account.

    From `running` too: a job that died is run again and finds the run already claimed. Committed
    before anything is read, so a purge from here on can hand the run back.
    """
    async with scoped_transaction(engine, user_id) as conn:
        return await runs_repo.set_run_status_where(
            conn, run_id, "running", allowed_from=("queued", "running")
        )


async def _finish(
    engine: AsyncEngine,
    store: ObjectStore,
    bundle: _BuiltBundle,
    *,
    run_id: UUID,
    user_id: UUID,
    master_key: str,
    ttl_hours: int,
) -> bool:
    """Store the bundle and complete the run; False, with nothing stored, if it isn't `running`.

    The run's status, the audit event and the bundle row commit together. If they don't, the object
    is deleted again; should that fail too, it stays unreadable, since its key was never saved.
    """
    stored: StoredObject | None = None
    committed = False
    try:
        async with scoped_transaction(engine, user_id) as conn:
            # The run before the object: account deletion takes its locks in that order, and the
            # other way round the two would deadlock. It also holds off a purge until this commits.
            if not await runs_repo.set_run_status_where(
                conn, run_id, "succeeded", allowed_from=("running",), finished=True
            ):
                return False
            stored = await put_object(
                conn,
                store,
                owner_user_id=user_id,
                data=bundle.archive,
                master_key=master_key,
                prefix=_OBJECT_PREFIX,
            )
            await write_audit_event(conn, "export", bundle.counts)
            await bundles_repo.insert_bundle(
                conn,
                run_id=run_id,
                owner_user_id=user_id,
                object_ref=stored.key_path,
                wrapped_key=stored.wrapped_key,
                includes_special_category=bundle.includes_special_category,
                ttl_hours=ttl_hours,
            )
        committed = True
    finally:
        if stored is not None and not committed:
            await delete_object(store, key_path=stored.key_path)
    return True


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
