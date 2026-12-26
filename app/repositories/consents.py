"""Data access for `consents` — the only place consent SQL lives. RLS-scoped to the caller.

Rows are never deleted: a revoked or superseded consent keeps its row with `revoked_at` set, as the
record of what was agreed and when. `uq_consents_active` allows one non-revoked row per purpose.
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


@dataclass(frozen=True)
class ActiveConsent:
    purpose: str
    policy_version: str
    granted_at: datetime


async def has_active_consent(conn: AsyncConnection, purpose: str) -> bool:
    """True if the caller holds a non-revoked consent row for `purpose` (RLS-scoped to the user)."""
    result = await conn.execute(
        text("SELECT 1 FROM consents WHERE purpose = :purpose AND revoked_at IS NULL LIMIT 1"),
        {"purpose": purpose},
    )
    return result.first() is not None


async def get_active_policy_version(
    conn: AsyncConnection, purpose: str, *, hold: bool = False
) -> str | None:
    """The policy version of the caller's active consent for `purpose`; None if there is none.

    With `hold`, a withdrawal waits until `conn`'s transaction ends.
    """
    query = "SELECT policy_version FROM consents WHERE purpose = :purpose AND revoked_at IS NULL"
    result = await conn.execute(text(f"{query} FOR SHARE" if hold else query), {"purpose": purpose})
    policy_version: str | None = result.scalar_one_or_none()
    return policy_version


async def list_active_consents(conn: AsyncConnection, user_id: UUID) -> list[ActiveConsent]:
    """The user's non-revoked consents, at most one per purpose."""
    result = await conn.execute(
        text(
            "SELECT purpose, policy_version, granted_at FROM consents "
            "WHERE user_id = :user_id AND revoked_at IS NULL"
        ),
        {"user_id": user_id},
    )
    return [ActiveConsent(purpose=r[0], policy_version=r[1], granted_at=r[2]) for r in result]


async def activate_consent(
    conn: AsyncConnection,
    user_id: UUID,
    purpose: str,
    *,
    policy_version: str,
    special_category: bool,
) -> bool:
    """Make `policy_version` the active consent for `purpose`; False if it already was.

    A consent for another version is closed first and kept. Two concurrent grants both reach the
    insert; the unique index lets one through and the other reports no change.
    """
    await conn.execute(
        text(
            "UPDATE consents SET revoked_at = now() WHERE user_id = :user_id "
            "AND purpose = :purpose AND revoked_at IS NULL AND policy_version <> :policy_version"
        ),
        {"user_id": user_id, "purpose": purpose, "policy_version": policy_version},
    )
    result = await conn.execute(
        text(
            "INSERT INTO consents (user_id, purpose, special_category, policy_version) "
            "VALUES (:user_id, :purpose, :special_category, :policy_version) "
            "ON CONFLICT (user_id, purpose) WHERE revoked_at IS NULL DO NOTHING RETURNING id"
        ),
        {
            "user_id": user_id,
            "purpose": purpose,
            "special_category": special_category,
            "policy_version": policy_version,
        },
    )
    return result.first() is not None


async def revoke_active_consent(conn: AsyncConnection, user_id: UUID, purpose: str) -> str | None:
    """Revoke the active consent for `purpose`; returns its policy version, None if none was."""
    result = await conn.execute(
        text(
            "UPDATE consents SET revoked_at = now() WHERE user_id = :user_id "
            "AND purpose = :purpose AND revoked_at IS NULL RETURNING policy_version"
        ),
        {"user_id": user_id, "purpose": purpose},
    )
    policy_version: str | None = result.scalar_one_or_none()
    return policy_version
