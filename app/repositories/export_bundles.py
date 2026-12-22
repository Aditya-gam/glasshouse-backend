"""Data access for `export_bundles` — finished data exports and their expiry (W5).

The download reads through the app role (RLS + the explicit owner check). The purge has to see every
user's expired bundles, so its two functions run on the owner connection.
"""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


@dataclass(frozen=True)
class ExportBundle:
    object_ref: str
    wrapped_key: bytes
    includes_special_category: bool


@dataclass(frozen=True)
class ExpiredBundle:
    run_id: UUID
    object_ref: str


async def insert_bundle(
    conn: AsyncConnection,
    *,
    run_id: UUID,
    owner_user_id: UUID,
    object_ref: str,
    wrapped_key: bytes,
    includes_special_category: bool,
    ttl_hours: int,
) -> None:
    """Record a stored bundle; it is downloadable for `ttl_hours` from now."""
    await conn.execute(
        text(
            "INSERT INTO export_bundles (run_id, owner_user_id, object_ref, wrapped_key, "
            "includes_special_category, expires_at) VALUES (:run_id, :owner, :object_ref, "
            ":wrapped_key, :special, now() + make_interval(hours => :ttl_hours))"
        ),
        {
            "run_id": run_id,
            "owner": owner_user_id,
            "object_ref": object_ref,
            "wrapped_key": wrapped_key,
            "special": includes_special_category,
            "ttl_hours": ttl_hours,
        },
    )


async def get_unexpired_bundle(
    conn: AsyncConnection, run_id: UUID, owner_user_id: UUID
) -> ExportBundle | None:
    """The user's bundle for this run, or None if absent, expired or another user's."""
    result = await conn.execute(
        text(
            "SELECT object_ref, wrapped_key, includes_special_category FROM export_bundles "
            "WHERE run_id = :run_id AND owner_user_id = :owner AND expires_at > now()"
        ),
        {"run_id": run_id, "owner": owner_user_id},
    )
    row = result.first()
    if row is None:
        return None
    return ExportBundle(object_ref=row[0], wrapped_key=row[1], includes_special_category=row[2])


async def list_expired_bundles(conn: AsyncConnection) -> list[ExpiredBundle]:
    """Every user's expired bundles, oldest first. Privileged — run on an owner connection.

    `row_security = off` does not bypass RLS; it makes Postgres raise if RLS would filter the query.
    The table forces RLS on its owner too, so under an owner role without BYPASSRLS the purge would
    otherwise find nothing, report success, and keep every bundle for good.
    """
    await conn.execute(text("SET LOCAL row_security = off"))
    result = await conn.execute(
        text(
            "SELECT run_id, object_ref FROM export_bundles "
            "WHERE expires_at <= now() ORDER BY expires_at"
        )
    )
    return [ExpiredBundle(run_id=row[0], object_ref=row[1]) for row in result]


async def delete_bundle(conn: AsyncConnection, run_id: UUID) -> None:
    """Drop a bundle's row (and with it the wrapped key). Privileged, like the listing."""
    await conn.execute(text("SET LOCAL row_security = off"))
    await conn.execute(
        text("DELETE FROM export_bundles WHERE run_id = :run_id"), {"run_id": run_id}
    )
