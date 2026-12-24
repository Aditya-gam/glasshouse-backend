"""Envelope-crypto helpers (decrypt model A — the DEK never leaves Postgres).

Encryption/decryption of T2 columns happens inside the `SECURITY DEFINER`
`encrypt_field`/`decrypt_field` functions (composed into repository queries); this
module owns the one privileged operation the app issues directly: provisioning a
user's wrapped DEK. The master key is always passed as a bound parameter, never
interpolated — and this module never logs keys or plaintext.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_crypto_settings
from app.core.keys import require_random_key


def get_master_key() -> str:
    """Return the field-encryption master key (the bound parameter for the crypto functions).

    The KMS-unwrap seam: MVP returns the env ``MASTER_KEY``; in prod the KMS-wrapped master key
    is decrypted in memory here and never stored. Raises `InvalidKeyError` unless it is a random
    256-bit key in hex: the crypto functions don't stretch it (migration 0019), so a guessable one
    would leave every user's data key open to guessing.
    """
    return require_random_key("MASTER_KEY", get_crypto_settings().master_key)


async def provision_user_dek(conn: AsyncConnection, user_id: UUID, master_key: str) -> None:
    """Create the user's wrapped DEK. Privileged — run on an owner connection.

    The DEK is generated and wrapped entirely in SQL, so the raw key never enters
    the application process.
    """
    await conn.execute(
        text("SELECT provision_user_dek(:uid, :mk)"),
        {"uid": user_id, "mk": master_key},
    )


async def has_user_dek(conn: AsyncConnection, user_id: UUID) -> bool:
    """Whether the user's wrapped DEK exists. Privileged — the app role can't read `data_keys`."""
    result = await conn.execute(
        text("SELECT 1 FROM data_keys WHERE user_id = :uid"),
        {"uid": user_id},
    )
    return result.first() is not None


async def ensure_user_dek(conn: AsyncConnection, user_id: UUID, master_key: str) -> None:
    """Create the user's wrapped DEK unless it exists. Privileged — run on an owner connection.

    The lock makes concurrent first uses (an upload and an export) safe: the second one waits, then
    sees the key. It is transaction-scoped, so call this inside a transaction.
    """
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(CAST(:uid AS text), 0))"),
        {"uid": str(user_id)},
    )
    if not await has_user_dek(conn, user_id):
        await provision_user_dek(conn, user_id, master_key)
