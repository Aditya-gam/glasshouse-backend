"""Data access for `connected_accounts` — the caller's linked platforms. Never selects a token."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


@dataclass(frozen=True)
class ConnectedAccountRow:
    id: UUID
    platform: str
    status: str


async def list_connected_accounts(
    conn: AsyncConnection, user_id: UUID
) -> list[ConnectedAccountRow]:
    """The user's linked accounts, oldest first (RLS + the explicit owner check)."""
    result = await conn.execute(
        text(
            "SELECT id, platform, status FROM connected_accounts "
            "WHERE user_id = :user_id ORDER BY created_at, id"
        ),
        {"user_id": user_id},
    )
    return [ConnectedAccountRow(id=row[0], platform=row[1], status=row[2]) for row in result]
