"""Data access for `deleted_logins` — which Clerk logins were deleted, as keyed hashes.

Owner engine only: the app role has no privilege on the table. Callers pass the hash, never the
Clerk id (`services/deleted_logins` computes it).
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def lock(conn: AsyncConnection, login_hmac: str) -> None:
    """Serialize everything that creates or deletes this login, until the transaction ends."""
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"clerk-login:{login_hmac}"},
    )


async def add(conn: AsyncConnection, login_hmac: str, *, days: int) -> None:
    """Remember the login for `days`; a repeat keeps the first expiry."""
    await conn.execute(
        text(
            "INSERT INTO deleted_logins (login_hmac, expires_at) "
            "VALUES (:hmac, now() + make_interval(days => :days)) "
            "ON CONFLICT (login_hmac) DO NOTHING"
        ),
        {"hmac": login_hmac, "days": days},
    )


async def exists(conn: AsyncConnection, login_hmac: str) -> bool:
    result = await conn.execute(
        text("SELECT 1 FROM deleted_logins WHERE login_hmac = :hmac AND expires_at > now()"),
        {"hmac": login_hmac},
    )
    return result.first() is not None


async def delete_expired(conn: AsyncConnection) -> int:
    """Delete what has expired; returns how many."""
    result = await conn.execute(text("DELETE FROM deleted_logins WHERE expires_at <= now()"))
    return result.rowcount
