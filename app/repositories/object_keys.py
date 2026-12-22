"""Wrap / unwrap per-object keys with the user's DEK (write-paths D1). SQL lives only here.

A per-object AES key is wrapped via the SECURITY DEFINER `encrypt_field` and unwrapped via
`decrypt_field` — so the DEK never leaves Postgres and the master key is a **bound parameter**,
never interpolated (security rules 2, 3). The wrapped key is a T2 value the caller stores beside the
object reference; unwrapping needs the user's live DEK, so erasing `data_keys` makes it — and the
object — unrecoverable (crypto-shred). The key crosses as base64 text (`encrypt_field` takes text);
neither the key nor the plaintext is ever logged.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

_NO_DATA_FOUND = "P0002"  # PL/pgSQL 'no_data_found' — decrypt_field raises it when the DEK is gone


def _object_write_lock(owner_user_id: UUID) -> dict[str, str]:
    """One advisory lock per user: shared by object writes, taken exclusively by erasure.

    Advisory because the app role has no privilege on `data_keys`, the row that is really at stake.
    """
    return {"key": f"object-write:{owner_user_id}"}


async def allow_object_write(conn: AsyncConnection, owner_user_id: UUID) -> None:
    """Hold off the owner's erasure until this transaction ends; waits if one is under way."""
    await conn.execute(
        text("SELECT pg_advisory_xact_lock_shared(hashtextextended(:key, 0))"),
        _object_write_lock(owner_user_id),
    )


async def block_object_writes(conn: AsyncConnection, owner_user_id: UUID) -> None:
    """Wait for the owner's object writes to end, then block new ones for this transaction."""
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        _object_write_lock(owner_user_id),
    )


async def wrap_object_key(
    conn: AsyncConnection, *, owner_user_id: UUID, key_b64: str, master_key: str
) -> bytes:
    """Wrap a base64 object key under `owner_user_id`'s DEK; returns the ciphertext (a T2 value)."""
    result = await conn.execute(
        text("SELECT encrypt_field(:owner, :key, :mk)"),
        {"owner": owner_user_id, "key": key_b64, "mk": master_key},
    )
    wrapped: bytes = result.scalar_one()
    return wrapped


async def unwrap_object_key(
    conn: AsyncConnection, *, wrapped_key: bytes, master_key: str
) -> str | None:
    """Unwrap to the base64 object key using the caller's DEK (RLS `app_user_id()`); None if shred.

    Returns None when the DEK is gone (erased user): `decrypt_field` raises `no_data_found`, which
    we translate so the caller fails closed (crypto-shred) rather than surfacing a raw DB error.
    """
    try:
        result = await conn.execute(
            text("SELECT decrypt_field(app_user_id(), :wrapped, :mk)::text"),
            {"wrapped": wrapped_key, "mk": master_key},
        )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == _NO_DATA_FOUND:
            return None
        raise
    key_b64: str | None = result.scalar_one_or_none()
    return key_b64
