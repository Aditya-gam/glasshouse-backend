"""Data access for `audit_log` — append-only (write-paths D6).

The app role has no privilege on the table; `write_audit_event` (migration 0011, SECURITY DEFINER)
is the only way in, and it takes the user from the RLS context, never from the caller.
"""

import json
from collections.abc import Mapping
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

AuditAction = Literal[
    "consent_granted", "consent_revoked", "export", "erase", "connect", "disconnect"
]


async def write_audit_event(
    conn: AsyncConnection, action: AuditAction, detail: Mapping[str, str | int]
) -> None:
    """Append one event for the scoped user, in the caller's transaction.

    `detail` is non-sensitive metadata only (purpose, policy version, counts) — never content, keys
    or anything the user wrote.
    """
    await conn.execute(
        text("SELECT write_audit_event(:action, CAST(:detail AS jsonb))"),
        {"action": action, "detail": json.dumps(dict(detail))},
    )
