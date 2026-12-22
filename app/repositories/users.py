"""Data access for `users` — the authentication lookup, the Clerk mirror, and erasure."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def get_user_id_by_clerk_id(conn: AsyncConnection, clerk_user_id: str) -> UUID | None:
    """Resolve the internal users.id for a Clerk subject; None if not synced yet."""
    result = await conn.execute(
        text("SELECT id FROM users WHERE clerk_user_id = :cid"),
        {"cid": clerk_user_id},
    )
    row = result.first()
    if row is None:
        return None
    user_id: UUID = row[0]
    return user_id


@dataclass(frozen=True)
class AccountIdentity:
    email: str | None
    clerk_user_id: str | None
    created_at: datetime


async def get_account_identity(conn: AsyncConnection, user_id: UUID) -> AccountIdentity | None:
    """What `users` holds about one user. Privileged — of these the app role can read only `id`."""
    result = await conn.execute(
        text("SELECT email, clerk_user_id, created_at FROM users WHERE id = :id"),
        {"id": user_id},
    )
    row = result.first()
    if row is None:
        return None
    return AccountIdentity(email=row[0], clerk_user_id=row[1], created_at=row[2])


async def get_retention(conn: AsyncConnection, user_id: UUID) -> str | None:
    """The user's retention setting (RLS-scoped), or None if there is no such user."""
    result = await conn.execute(text("SELECT retention FROM users WHERE id = :id"), {"id": user_id})
    retention: str | None = result.scalar_one_or_none()
    return retention


async def set_retention(conn: AsyncConnection, user_id: UUID, retention: str) -> None:
    """Change the user's own retention setting (RLS-scoped)."""
    await conn.execute(
        text("UPDATE users SET retention = :retention WHERE id = :id"),
        {"retention": retention, "id": user_id},
    )


async def upsert_user(conn: AsyncConnection, clerk_user_id: str, email: str | None) -> None:
    """Create the users mirror for a new Clerk subject; repeats update it (idempotent)."""
    await conn.execute(
        text(
            "INSERT INTO users (clerk_user_id, email) VALUES (:cid, :email) "
            "ON CONFLICT (clerk_user_id) DO UPDATE SET email = EXCLUDED.email"
        ),
        {"cid": clerk_user_id, "email": email},
    )


async def update_user_email(conn: AsyncConnection, clerk_user_id: str, email: str | None) -> None:
    """Update an existing user's email; never creates a row, so it can't revive an erased user."""
    await conn.execute(
        text("UPDATE users SET email = :email WHERE clerk_user_id = :cid"),
        {"cid": clerk_user_id, "email": email},
    )


async def lock_account(conn: AsyncConnection, user_id: UUID, *, wait_ms: int) -> bool:
    """Lock the user, their profiles and runs against every other writer; False if no such user.

    `wait_ms` bounds each lock wait, here and later in the transaction. Runs come first because a
    job locks its run and only then writes rows that need the profile: taking the profile first
    would deadlock with it. They are locked again at the end to catch a run that was committed while
    this was waiting for the profile.
    """
    await conn.execute(
        text("SELECT set_config('lock_timeout', :wait, true)"), {"wait": f"{wait_ms}ms"}
    )
    await _lock_runs(conn, user_id)
    user = await conn.execute(
        text("SELECT 1 FROM users WHERE id = :uid FOR UPDATE"), {"uid": user_id}
    )
    if user.first() is None:
        return False
    await conn.execute(
        text("SELECT 1 FROM profiles WHERE user_id = :uid FOR UPDATE"), {"uid": user_id}
    )
    await _lock_runs(conn, user_id)
    return True


async def _lock_runs(conn: AsyncConnection, user_id: UUID) -> None:
    await conn.execute(
        text(
            "SELECT 1 FROM runs WHERE profile_id IN "
            "(SELECT id FROM profiles WHERE user_id = :uid) FOR UPDATE"
        ),
        {"uid": user_id},
    )


async def delete_user(conn: AsyncConnection, user_id: UUID) -> None:
    """Delete the user; the cascade drops every owned row + the DEK. `audit_log` rows stay, with a
    null `user_id`. Call through `services/erasure`, which also deletes the objects."""
    await conn.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": user_id})


async def ensure_user(conn: AsyncConnection, user_id: UUID) -> None:
    """Create a user with a caller-chosen (deterministic) id; a no-op if it exists.

    Used by the benchmark seed for the synthetic-data owner (no Clerk identity).
    """
    await conn.execute(
        text("INSERT INTO users (id) VALUES (:id) ON CONFLICT (id) DO NOTHING"),
        {"id": user_id},
    )
