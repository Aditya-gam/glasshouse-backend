"""Imports — an uploaded export, from the encrypted staging object to stored items (W2, D1–D3).

The API side checks consent, stages the bundle encrypted and creates the queued `ingestion` run; the
worker side opens the bundle, drops what the user did not write, and persists the rest through the
ingestion service. Consent is checked at every step that stores or processes anything, so a
withdrawal takes effect even while an upload is in flight or queued.

These functions take an engine, not a connection: an upload or an embedding pass can take minutes,
and no database transaction may stay open while waiting for a client. Content, filenames and keys
are never logged.
"""

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from cryptography.exceptions import InvalidTag
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.config import get_import_settings
from app.db.crypto import ensure_user_dek
from app.db.rls import scoped_transaction
from app.ingestion.base import SourceAdapter
from app.ingestion.bundle import UploadPlatform
from app.ingestion.sources.reddit_export import RedditExportAdapter
from app.ingestion.sources.x_archive import XArchiveAdapter
from app.repositories import import_sources as import_sources_repo
from app.repositories import profiles as profiles_repo
from app.repositories import runs as runs_repo
from app.retrieval.embedder import Embedder
from app.services import objects
from app.services.consent import ConsentRequiredError, require_consent
from app.services.ingestion import ParsedExport, parse_and_drop, persist_items
from app.storage.base import ObjectNotFound, ObjectStore

INGESTION_VERSION = "ingestion_v1"
_STAGING_PREFIX = "staging"


class UnreadableExportError(Exception):
    """The staged export does not parse. Carries no cause: a parse error can quote the content."""


class ImportCanceledError(Exception):
    """The run was canceled while it was being processed; nothing from it is kept."""


# Trying again cannot change these.
_PERMANENT_FAILURES = (
    ConsentRequiredError,
    UnreadableExportError,
    ImportCanceledError,
    ObjectNotFound,
    objects.ObjectUnrecoverable,
    InvalidTag,
)


@dataclass(frozen=True)
class AcceptedImport:
    """The run an upload maps to. `created` is False when an earlier request already made it."""

    run_id: UUID
    status: str
    created: bool


def _run_key(user_id: UUID, idempotency_key: str) -> str:
    """The run key for a client's `Idempotency-Key`: per endpoint, of fixed length.

    `runs.idempotency_key` is unique per user, across every run type, so the raw header could match
    a run of a different type. The user id stays in the hash so that existing keys keep matching.
    """
    return hashlib.sha256(f"import:{user_id}:{idempotency_key}".encode()).hexdigest()


async def _find_accepted(
    conn: AsyncConnection, user_id: UUID, idempotency_key: str | None
) -> AcceptedImport | None:
    if idempotency_key is None:
        return None
    run = await runs_repo.get_run_by_idempotency_key(
        conn, user_id, _run_key(user_id, idempotency_key)
    )
    return None if run is None else AcceptedImport(run_id=run.id, status=run.status, created=False)


async def check_upload(
    engine: AsyncEngine, *, user_id: UUID, idempotency_key: str | None
) -> AcceptedImport | None:
    """Gate an upload before its body is read; returns the earlier import if this is a retry."""
    async with scoped_transaction(engine, user_id) as conn:
        await require_consent(conn, "self_audit")
        return await _find_accepted(conn, user_id, idempotency_key)


async def stage_upload(
    engine: AsyncEngine,
    owner_engine: AsyncEngine,
    store: ObjectStore,
    *,
    user_id: UUID,
    platform: UploadPlatform,
    bundle: bytes,
    idempotency_key: str | None,
    master_key: str,
) -> AcceptedImport:
    """Store the bundle encrypted and create its import + queued run, committed on return.

    `owner_engine` only creates the user's data key: this may be the first thing they ever encrypt,
    and the app role cannot touch `data_keys`.
    """
    async with owner_engine.begin() as conn:
        await ensure_user_dek(conn, user_id, master_key)
    stored: objects.StoredObject | None = None
    try:
        async with scoped_transaction(engine, user_id) as conn:
            await require_consent(conn, "self_audit")  # withdrawn during a slow upload
            profile_id = await profiles_repo.get_or_create_self_profile(conn, user_id)
            # Before the object is stored, so a concurrent request with the same key stops here.
            run_id = await runs_repo.insert_run_v2(
                conn,
                profile_id,
                run_type="ingestion",
                status="queued",
                engine_version=INGESTION_VERSION,
                idempotency_key=_run_key(user_id, idempotency_key) if idempotency_key else None,
            )
            stored = await objects.put_object(
                conn,
                store,
                owner_user_id=user_id,
                data=bundle,
                master_key=master_key,
                prefix=_STAGING_PREFIX,
            )
            await import_sources_repo.create_staged_upload(
                conn,
                profile_id,
                platform=platform,
                run_id=run_id,
                object_ref=stored.key_path,
                key_ct=stored.wrapped_key,
            )
    except Exception as exc:
        if stored is not None:  # the row that would find it again was rolled back
            await objects.delete_object(store, key_path=stored.key_path)
        if isinstance(exc, IntegrityError):
            async with scoped_transaction(engine, user_id) as conn:
                accepted = await _find_accepted(conn, user_id, idempotency_key)
            if accepted is not None:
                return accepted
        raise
    return AcceptedImport(run_id=run_id, status="queued", created=True)


def _parse(platform: str, bundle: bytes, max_records: int) -> ParsedExport:
    adapter: SourceAdapter = (
        RedditExportAdapter(bundle) if platform == "reddit" else XArchiveAdapter(bundle)
    )
    try:
        return parse_and_drop(adapter, max_records=max_records)
    except Exception:  # untrusted input: any parser error means the same thing
        raise UnreadableExportError from None


async def _process(
    engine: AsyncEngine,
    store: ObjectStore,
    embedder: Embedder,
    *,
    user_id: UUID,
    run_id: UUID,
    master_key: str,
) -> None:
    async with scoped_transaction(engine, user_id) as conn:
        # From `running` too: a retry picks up a run its earlier attempt had already claimed.
        if not await runs_repo.set_run_status_where(
            conn, run_id, "running", allowed_from=("queued", "running")
        ):
            return  # finished, canceled, or gone with the account
        await require_consent(conn, "self_audit")
        staged = await import_sources_repo.get_staged_upload(conn, run_id)
        if staged is None:
            raise ObjectNotFound(str(run_id))
        bundle = await objects.get_object(
            conn,
            store,
            key_path=staged.object_ref,
            wrapped_key=staged.key_ct,
            master_key=master_key,
        )

    parsed = await asyncio.to_thread(
        _parse, staged.platform, bundle, get_import_settings().max_records
    )

    async with scoped_transaction(engine, user_id) as conn:
        await require_consent(conn, "self_audit")
        await persist_items(
            conn,
            embedder,
            owner_user_id=user_id,
            items=parsed.items,
            method="upload",
            master_key=master_key,
            profile_id=staged.profile_id,
            import_source_id=staged.import_source_id,
        )
        await import_sources_repo.set_counts(
            conn, staged.import_source_id, kept=len(parsed.items), dropped=parsed.dropped_count
        )
        if not await runs_repo.set_run_status_where(
            conn, run_id, "succeeded", allowed_from=("running",), finished=True
        ):
            raise ImportCanceledError  # rolls the items back with the transaction


async def fail_import(engine: AsyncEngine, *, user_id: UUID, run_id: UUID) -> None:
    """Mark the run failed, unless it already finished or was canceled."""
    async with scoped_transaction(engine, user_id) as conn:
        await runs_repo.set_run_status_where(
            conn, run_id, "failed", allowed_from=("queued", "running"), finished=True
        )


async def discard_staged_upload(
    engine: AsyncEngine, store: ObjectStore, *, user_id: UUID, run_id: UUID
) -> None:
    """Delete the staged upload; a no-op if it is already gone.

    The reference is cleared only after the store confirms the delete, so a failure leaves something
    to retry from.
    """
    async with scoped_transaction(engine, user_id) as conn:
        staged = await import_sources_repo.get_staged_upload(conn, run_id)
        if staged is None:
            return
        await objects.delete_object(store, key_path=staged.object_ref)
        await import_sources_repo.clear_staging(conn, staged.import_source_id)


async def abandon_upload(
    engine: AsyncEngine, store: ObjectStore, *, user_id: UUID, run_id: UUID
) -> None:
    """Undo `stage_upload` when its job could not be queued.

    The run goes too, not just its status: it holds the client's idempotency key, and keeping it
    would answer every retry with this failure.
    """
    await fail_import(engine, user_id=user_id, run_id=run_id)
    await discard_staged_upload(engine, store, user_id=user_id, run_id=run_id)
    async with scoped_transaction(engine, user_id) as conn:
        await import_sources_repo.delete_unprocessed_import(conn, run_id)


async def list_stranded_uploads(
    owner_engine: AsyncEngine, *, older_than: timedelta
) -> list[tuple[UUID, UUID]]:
    """`(user_id, run_id)` of staged uploads that no job will finish. Reads ids across all users."""
    async with owner_engine.connect() as conn:
        return await import_sources_repo.list_stranded_uploads(conn, older_than=older_than)


async def process_import(
    engine: AsyncEngine,
    store: ObjectStore,
    embedder: Embedder,
    *,
    user_id: UUID,
    run_id: UUID,
    master_key: str,
) -> str | None:
    """Run a queued import to a final state and delete its staged upload.

    Returns the name of the permanent failure, if there was one. Any other exception is worth
    retrying: the run stays `running`, the staged upload stays in place, and this can be called
    again — also after it finished, when it only deletes what is still staged.
    """
    failure: str | None = None
    try:
        await _process(
            engine, store, embedder, user_id=user_id, run_id=run_id, master_key=master_key
        )
    except _PERMANENT_FAILURES as exc:
        failure = type(exc).__name__
        await fail_import(engine, user_id=user_id, run_id=run_id)
    await discard_staged_upload(engine, store, user_id=user_id, run_id=run_id)
    return failure
