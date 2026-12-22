"""Remembering deleted logins, so a late Clerk event can't bring a deleted account back.

Clerk retries webhooks, delivers them in any order, and lets a `user.created` message be replayed
for 30 days. One that arrives after the deletion would recreate the account with the person's email.
So a deletion leaves a keyed hash of the Clerk id and an expiry date behind, and nothing else: no
email, no user id. The hash is keyed, so the table alone can't tell anyone whether a Clerk id they
know was deleted.

Someone who signs up again gets a new Clerk id and is not affected.
"""

import hashlib
import hmac

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.config import get_deleted_login_settings
from app.repositories import deleted_logins as deleted_logins_repo


class HashKeyMissingError(RuntimeError):
    """`DELETED_LOGIN_HASH_KEY` is not set. Fail closed: neither create nor delete a login."""

    def __init__(self) -> None:
        super().__init__("DELETED_LOGIN_HASH_KEY is not configured")


def _login_hmac(clerk_user_id: str) -> str:
    key = get_deleted_login_settings().hash_key
    if not key:
        raise HashKeyMissingError
    return hmac.new(key.encode(), clerk_user_id.encode(), hashlib.sha256).hexdigest()


async def remember_deleted_login(conn: AsyncConnection, clerk_user_id: str) -> None:
    """Record the deletion in the caller's transaction (owner engine).

    Waits for a creation of the same login that is under way, so one of the two always sees the
    other. In a transaction that also locks the account, call this first: a creation takes the locks
    in that order.
    """
    login_hmac = _login_hmac(clerk_user_id)
    await deleted_logins_repo.lock(conn, login_hmac)
    await deleted_logins_repo.add(conn, login_hmac, days=get_deleted_login_settings().days)


async def is_deleted_login(conn: AsyncConnection, clerk_user_id: str) -> bool:
    """Whether the login was deleted recently. The answer holds until `conn`'s transaction ends."""
    login_hmac = _login_hmac(clerk_user_id)
    await deleted_logins_repo.lock(conn, login_hmac)
    return await deleted_logins_repo.exists(conn, login_hmac)


async def purge_deleted_logins(engine: AsyncEngine) -> int:
    """Forget every login whose time is up; returns how many."""
    async with engine.begin() as conn:
        return await deleted_logins_repo.delete_expired(conn)
