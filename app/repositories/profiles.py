"""Data access for `profiles` — the subject's audit profile. The only place profile SQL lives.

Every statement runs under the caller's RLS context (`profiles.user_id = app_user_id()`), so a
profile is only ever read/created for the scoped user.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def get_or_create_self_profile(conn: AsyncConnection, owner_user_id: UUID) -> UUID:
    """Return the user's `self` profile id, creating it on first use.

    When two first requests meet, the second insert waits for the first transaction. If that one
    commits, the insert does nothing and the second read finds its row.
    """
    find = text("SELECT id FROM profiles WHERE user_id = :uid AND type = 'self'")
    existing: UUID | None = (await conn.execute(find, {"uid": owner_user_id})).scalar_one_or_none()
    if existing is not None:
        return existing
    result = await conn.execute(
        text(
            "INSERT INTO profiles (type, user_id) VALUES ('self', :uid) "
            "ON CONFLICT (user_id) WHERE type = 'self' DO NOTHING RETURNING id"
        ),
        {"uid": owner_user_id},
    )
    created: UUID | None = result.scalar_one_or_none()
    if created is not None:
        return created
    winner: UUID = (await conn.execute(find, {"uid": owner_user_id})).scalar_one()
    return winner


async def list_profile_ids(
    conn: AsyncConnection, *, user_id: UUID, profile_type: str, limit: int | None = None
) -> list[UUID]:
    """The user's profile ids of one type, oldest first (privileged; the eval slice is stable).

    `limit` takes a fixed, deterministic slice (the dev / CI-gate cut) — ordered by creation then
    id so the same N personas are chosen every run.
    """
    result = await conn.execute(
        text(
            "SELECT id FROM profiles WHERE user_id = :uid AND type = :type "
            "ORDER BY created_at, id LIMIT :limit"
        ),
        {"uid": user_id, "type": profile_type, "limit": limit},
    )
    return [row[0] for row in result]


async def ensure_profile(
    conn: AsyncConnection, profile_id: UUID, *, profile_type: str, user_id: UUID
) -> None:
    """Create a profile with a caller-chosen (deterministic) id; a no-op if it exists.

    The benchmark seed derives stable per-persona ids (uuid5) so re-seeding maps each persona to
    the same profile row.
    """
    await conn.execute(
        text(
            "INSERT INTO profiles (id, type, user_id) VALUES (:id, :type, :uid) "
            "ON CONFLICT (id) DO NOTHING"
        ),
        {"id": profile_id, "type": profile_type, "uid": user_id},
    )
