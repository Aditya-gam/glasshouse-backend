"""Row-Level Security context for a scoped session.

After authn, the request's session is scoped to a user by setting the `app.user_id`
GUC; every owned-table policy keys off it. Paired with app-layer scope checks
(defense-in-depth). The value is transaction-local, so call inside a transaction.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine


async def set_rls_context(conn: AsyncConnection, user_id: UUID) -> None:
    """Scope `conn`'s current transaction to `user_id` for RLS (transaction-local)."""
    await conn.execute(
        text("SELECT set_config('app.user_id', :uid, true)"),
        {"uid": str(user_id)},
    )


@asynccontextmanager
async def scoped_transaction(engine: AsyncEngine, user_id: UUID) -> AsyncIterator[AsyncConnection]:
    """One transaction scoped to `user_id`; commits on exit, rolls back on an exception."""
    async with engine.begin() as conn:
        await set_rls_context(conn, user_id)
        yield conn
