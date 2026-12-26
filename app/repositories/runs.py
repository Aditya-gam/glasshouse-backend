"""Data access for `runs` — the only place run SQL lives. Every statement is RLS-scoped."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


@dataclass(frozen=True)
class RunRow:
    id: UUID
    profile_id: UUID
    type: str
    status: str
    engine_version: str | None
    created_at: datetime
    finished_at: datetime | None
    error: str | None  # a code, never content


def _to_run_row(row: Any) -> RunRow:
    return RunRow(
        id=row[0],
        profile_id=row[1],
        type=row[2],
        status=row[3],
        engine_version=row[4],
        created_at=row[5],
        finished_at=row[6],
        error=row[7],
    )


async def insert_run_v2(
    conn: AsyncConnection,
    profile_id: UUID,
    *,
    run_type: str,
    status: str,
    engine_version: str,
    idempotency_key: str | None = None,
) -> UUID:
    """Insert a run against the v2 schema (profile-scoped); the M1.7+ attack path. RLS-scoped."""
    result = await conn.execute(
        text(
            "INSERT INTO runs (profile_id, type, status, engine_version, idempotency_key) "
            "VALUES (:profile_id, :type, :status, :ev, :idem) RETURNING id"
        ),
        {
            "profile_id": profile_id,
            "type": run_type,
            "status": status,
            "ev": engine_version,
            "idem": idempotency_key,
        },
    )
    run_id: UUID = result.scalar_one()
    return run_id


async def get_run_by_idempotency_key(
    conn: AsyncConnection, user_id: UUID, idempotency_key: str
) -> RunRow | None:
    """Return the user's prior run created with this key, or None.

    Lets `POST /v1/runs` dedupe client retries — the same key returns the same run, no re-run. Two
    users may use the same key, so the owner is checked here as well as by RLS.
    """
    result = await conn.execute(
        text(
            "SELECT r.id, r.profile_id, r.type, r.status, r.engine_version, r.created_at, "
            "  r.finished_at, r.error FROM runs r "
            "JOIN profiles p ON p.id = r.profile_id AND p.user_id = :user_id "
            "WHERE r.idempotency_key = :idem"
        ),
        {"user_id": user_id, "idem": idempotency_key},
    )
    row = result.first()
    if row is None:
        return None
    return _to_run_row(row)


async def get_active_run(
    conn: AsyncConnection, profile_id: UUID, *, run_type: str
) -> RunRow | None:
    """The profile's newest queued or running run of one type (RLS-scoped), or None."""
    result = await conn.execute(
        text(
            "SELECT id, profile_id, type, status, engine_version, created_at, finished_at, error "
            "FROM runs WHERE profile_id = :profile_id AND type = :type "
            "AND status IN ('queued', 'running') ORDER BY created_at DESC, id DESC LIMIT 1"
        ),
        {"profile_id": profile_id, "type": run_type},
    )
    row = result.first()
    if row is None:
        return None
    return _to_run_row(row)


async def set_run_status_where(
    conn: AsyncConnection,
    run_id: UUID,
    status: str,
    *,
    allowed_from: Sequence[str],
    finished: bool = False,
    error: str | None = None,
) -> bool:
    """Transition a run to `status` only if it is currently in `allowed_from`; True if applied.

    The guard serializes the worker and the cancel endpoint on the row (a plain `WHERE id` races):
    the worker claims `queued → running`, terminal transitions apply only from `running`, and cancel
    applies only from `queued`/`running` — so a canceled run is never resurrected and a finished run
    is never overwritten. Stamps `finished_at` at a terminal state. `error` is a code that clients
    read, never content.
    """
    result = await conn.execute(
        text(
            "UPDATE runs SET status = :status, "
            "finished_at = CASE WHEN :finished THEN now() ELSE finished_at END, "
            "error = CAST(:error AS text) "
            "WHERE id = :id AND status = ANY(:allowed) RETURNING id"
        ),
        {
            "status": status,
            "finished": finished,
            "error": error,
            "id": run_id,
            "allowed": list(allowed_from),
        },
    )
    return result.first() is not None


async def delete_queued_run(conn: AsyncConnection, run_id: UUID) -> bool:
    """Remove a run whose job could not be queued; False if a worker has claimed it after all."""
    result = await conn.execute(
        text("DELETE FROM runs WHERE id = :id AND status = 'queued'"), {"id": run_id}
    )
    return result.rowcount > 0


async def fail_abandoned_model_runs(
    conn: AsyncConnection, *, older_than: timedelta, error: str
) -> int:
    """Fail unfinished attack and remediation runs older than any job. Privileged: every user's."""
    # Raise if RLS would hide rows from this role, instead of reporting that nothing is abandoned.
    await conn.execute(text("SET LOCAL row_security = off"))
    result = await conn.execute(
        text(
            "UPDATE runs SET status = 'failed', finished_at = now(), error = :error "
            "WHERE type IN ('attack', 'remediation') AND status IN ('queued', 'running') "
            "  AND created_at < now() - CAST(:older_than AS interval)"
        ),
        {"error": error, "older_than": older_than},
    )
    return result.rowcount


async def list_runs_page(
    conn: AsyncConnection, *, limit: int, after: tuple[datetime, UUID] | None
) -> tuple[list[RunRow], tuple[datetime, UUID] | None]:
    """One keyset page of the caller's runs, newest first (RLS-scoped), + the next-page key or None.

    Keyset off the stable `(created_at, id)` key — not OFFSET, which re-scans and skips/dupes rows
    under concurrent inserts (api-design). Fetches `limit` + 1 to tell whether a next page exists;
    returns at most `limit` rows, plus the last row's key as the next cursor when more remain. A
    NULL `after` (first page) skips the keyset predicate.
    """
    ts, rid = after if after is not None else (None, None)
    result = await conn.execute(
        text(
            "SELECT id, profile_id, type, status, engine_version, created_at, finished_at, error "
            "FROM runs "
            "WHERE (CAST(:ts AS timestamptz) IS NULL "
            "       OR (created_at, id) < (CAST(:ts AS timestamptz), CAST(:rid AS uuid))) "
            "ORDER BY created_at DESC, id DESC LIMIT :fetch"
        ),
        {"ts": ts, "rid": rid, "fetch": limit + 1},
    )
    rows = [_to_run_row(row) for row in result]
    if len(rows) > limit:
        page = rows[:limit]
        return page, (page[-1].created_at, page[-1].id)
    return rows, None


async def get_run(conn: AsyncConnection, run_id: UUID) -> RunRow | None:
    """Return the run, or None if absent or RLS-hidden (another user's run)."""
    result = await conn.execute(
        text(
            "SELECT id, profile_id, type, status, engine_version, created_at, finished_at, error "
            "FROM runs WHERE id = :id"
        ),
        {"id": run_id},
    )
    row = result.first()
    if row is None:
        return None
    return _to_run_row(row)
