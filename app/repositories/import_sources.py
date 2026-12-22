"""Data access for `import_sources` — one data-import event (provenance). SQL lives only here.

RLS-scoped via the profile (`profile_id IN app_owned_profile_ids()`), so a row is only created
under a profile the scoped user owns.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def create_import_source(
    conn: AsyncConnection, profile_id: UUID, *, platform: str, method: str
) -> UUID:
    """Insert one import event (upload/connector/loader) and return its id."""
    result = await conn.execute(
        text(
            "INSERT INTO import_sources (profile_id, platform, method) "
            "VALUES (:profile_id, :platform, :method) RETURNING id"
        ),
        {"profile_id": profile_id, "platform": platform, "method": method},
    )
    import_source_id: UUID = result.scalar_one()
    return import_source_id


async def ensure_import_source(
    conn: AsyncConnection,
    source_id: UUID,
    profile_id: UUID,
    *,
    platform: str,
    method: str,
) -> None:
    """Create an import source with a caller-chosen (deterministic) id; a no-op if it exists.

    The benchmark seed reuses one loader source per persona profile, so re-seeding doesn't grow
    provenance rows. Real user imports keep `create_import_source` (one row per import event).
    """
    await conn.execute(
        text(
            "INSERT INTO import_sources (id, profile_id, platform, method) "
            "VALUES (:id, :profile_id, :platform, :method) ON CONFLICT (id) DO NOTHING"
        ),
        {"id": source_id, "profile_id": profile_id, "platform": platform, "method": method},
    )


# --- uploads (W2): the staged object, the run, the counts --------------------------------------


@dataclass(frozen=True)
class StagedUpload:
    """An upload still waiting in the store: where it is, its wrapped key, and where it goes."""

    import_source_id: UUID
    profile_id: UUID
    platform: str
    object_ref: str
    key_ct: bytes


async def create_staged_upload(
    conn: AsyncConnection,
    profile_id: UUID,
    *,
    platform: str,
    run_id: UUID,
    object_ref: str,
    key_ct: bytes,
) -> None:
    """Insert the import for an uploaded export: its run + the staged object and wrapped key."""
    await conn.execute(
        text(
            "INSERT INTO import_sources "
            "(profile_id, platform, method, run_id, staging_object_ref, staging_key_ct) "
            "VALUES (:profile_id, :platform, 'upload', :run_id, :ref, :key_ct)"
        ),
        {
            "profile_id": profile_id,
            "platform": platform,
            "run_id": run_id,
            "ref": object_ref,
            "key_ct": key_ct,
        },
    )


async def get_staged_upload(conn: AsyncConnection, run_id: UUID) -> StagedUpload | None:
    """The run's staged upload (RLS-scoped), or None once it has been deleted."""
    result = await conn.execute(
        text(
            "SELECT id, profile_id, platform, staging_object_ref, staging_key_ct "
            "FROM import_sources WHERE run_id = :run_id AND staging_object_ref IS NOT NULL"
        ),
        {"run_id": run_id},
    )
    row = result.first()
    if row is None:
        return None
    return StagedUpload(
        import_source_id=row[0],
        profile_id=row[1],
        platform=row[2],
        object_ref=row[3],
        key_ct=row[4],
    )


async def list_stranded_uploads(
    conn: AsyncConnection, *, older_than: timedelta
) -> list[tuple[UUID, UUID]]:
    """`(user_id, run_id)` of staged uploads no job will come back for. Privileged: every user's.

    Their run is over, or it is older than any job can be.
    """
    # Raise if RLS would hide rows from this role, instead of reporting that nothing is stranded.
    await conn.execute(text("SET LOCAL row_security = off"))
    result = await conn.execute(
        text(
            "SELECT p.user_id, r.id FROM import_sources s "
            "JOIN runs r ON r.id = s.run_id "
            "JOIN profiles p ON p.id = s.profile_id "
            "WHERE s.staging_object_ref IS NOT NULL AND p.user_id IS NOT NULL "
            "  AND (r.status IN ('succeeded', 'failed', 'canceled') "
            "       OR r.created_at < now() - CAST(:older_than AS interval))"
        ),
        {"older_than": older_than},
    )
    return [(row[0], row[1]) for row in result]


async def clear_staging(conn: AsyncConnection, import_source_id: UUID) -> None:
    """Forget the staged object and its key; call only after the store has deleted it."""
    await conn.execute(
        text(
            "UPDATE import_sources SET staging_object_ref = NULL, staging_key_ct = NULL "
            "WHERE id = :id"
        ),
        {"id": import_source_id},
    )


async def delete_unprocessed_import(conn: AsyncConnection, run_id: UUID) -> None:
    """Remove an import and its run as if they were never created (it holds no items yet)."""
    await conn.execute(
        text("DELETE FROM import_sources WHERE run_id = :run_id"), {"run_id": run_id}
    )
    await conn.execute(text("DELETE FROM runs WHERE id = :run_id"), {"run_id": run_id})


async def set_counts(
    conn: AsyncConnection, import_source_id: UUID, *, kept: int, dropped: int
) -> None:
    """Record how many items were the subject's own and how many were dropped as third-party."""
    await conn.execute(
        text(
            "UPDATE import_sources SET kept_count = :kept, dropped_count = :dropped WHERE id = :id"
        ),
        {"kept": kept, "dropped": dropped, "id": import_source_id},
    )


@dataclass(frozen=True)
class ImportRow:
    """One upload as the caller sees it; `status` is its run's."""

    id: UUID
    platform: str
    status: str
    run_id: UUID
    kept_count: int | None
    dropped_count: int | None
    created_at: datetime


# Joined to `runs`: benchmark and seeded sources have no run and are not the user's imports. The
# owner predicate is the app-layer check on top of RLS.
_SELECT_IMPORTS = (
    "SELECT s.id, s.platform, r.status, r.id, s.kept_count, s.dropped_count, s.created_at "
    "FROM import_sources s "
    "JOIN runs r ON r.id = s.run_id "
    "JOIN profiles p ON p.id = s.profile_id AND p.user_id = :user_id "
)


async def get_import(
    conn: AsyncConnection, import_source_id: UUID, *, user_id: UUID
) -> ImportRow | None:
    """One of the user's imports, or None if absent or another user's."""
    result = await conn.execute(
        text(_SELECT_IMPORTS + "WHERE s.id = :id"), {"id": import_source_id, "user_id": user_id}
    )
    row = result.first()
    return None if row is None else ImportRow(*row)


async def list_imports_page(
    conn: AsyncConnection,
    *,
    user_id: UUID,
    limit: int,
    after: tuple[datetime, UUID] | None = None,
) -> tuple[list[ImportRow], tuple[datetime, UUID] | None]:
    """One keyset page of the user's imports, newest first, + the next page's key or None.

    Same shape as `runs.list_runs_page`: reads `limit` + 1 rows to learn whether more remain.
    """
    ts, row_id = after if after is not None else (None, None)
    result = await conn.execute(
        text(
            _SELECT_IMPORTS + "WHERE (CAST(:ts AS timestamptz) IS NULL "
            "  OR (s.created_at, s.id) < (CAST(:ts AS timestamptz), CAST(:after_id AS uuid))) "
            "ORDER BY s.created_at DESC, s.id DESC LIMIT :fetch"
        ),
        {"user_id": user_id, "ts": ts, "after_id": row_id, "fetch": limit + 1},
    )
    rows = [ImportRow(*row) for row in result]
    if len(rows) > limit:
        page = rows[:limit]
        return page, (page[-1].created_at, page[-1].id)
    return rows, None
