"""Right to erasure — one path for `DELETE /v1/account` and Clerk's `user.deleted` (write-paths D5).

Everything happens in one transaction on the owner engine (the app role cannot delete `users` or
reach `data_keys`): take the locks → write the `erase` audit event → delete the user's objects →
delete the `users` row. The cascade removes every owned row and the DEK, so a copy of the user's
ciphertext kept anywhere else can't be decrypted (crypto-shred). The exception is a backup of this
database: it holds the wrapped DEK too, until it expires. If the objects can't be deleted, nothing
is committed and a retry starts over.

Work in flight. Every lock is held before anything is deleted:
  - A job is waited for only while it saves, up to `_LOCK_WAIT_MS`; then erasure gives up with
    nothing deleted (`ErasureBusyError`). A large import can take that long, because it embeds and
    stores all its posts in one transaction, and so can a slow upload to the object store.
  - Between its transactions a job is not waited for, and can't save what it worked out: the run,
    profile and user its rows refer to are gone. An audit or edit test finds that out before its
    next model call and sends nothing more. A queued job finds no run and does nothing.
  - An object being stored finishes first and is deleted with the rest. A later one finds no DEK and
    fails before anything is stored.
Nothing can recreate the data: every owned row needs the `users` row, only Clerk's `user.created`
creates one, and that event is ignored for a deleted login (`services/deleted_logins`).
"""

from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.rls import set_rls_context
from app.repositories import object_keys as object_keys_repo
from app.repositories import users as users_repo
from app.repositories.audit_log import write_audit_event
from app.services.deleted_logins import remember_deleted_login
from app.services.objects import delete_user_objects
from app.storage.base import ObjectStore

_LOCK_WAIT_MS = 10_000
_LOCK_SQLSTATES = frozenset({"55P03", "40P01"})  # lock_not_available (timed out), deadlock_detected


class ErasureBusyError(Exception):
    """A job or upload of this user is still saving; nothing was committed. Mapped to 503."""

    def __init__(self) -> None:
        super().__init__("a job is still using this account's data; try again when it has finished")


async def erase_user(engine: AsyncEngine, store: ObjectStore, user_id: UUID) -> None:
    """Permanently delete the user and everything they own; a no-op if they no longer exist.

    `engine` is the owner engine. `user_id` must come from a verified token or webhook, never from
    request input. Returns only after the commit.
    """
    try:
        async with engine.begin() as conn:
            await set_rls_context(conn, user_id)
            identity = await users_repo.get_account_identity(conn, user_id)
            if identity is None:
                return
            if identity.clerk_user_id is not None:
                await remember_deleted_login(conn, identity.clerk_user_id)
            if not await users_repo.lock_account(conn, user_id, wait_ms=_LOCK_WAIT_MS):
                return
            await object_keys_repo.block_object_writes(conn, user_id)
            await write_audit_event(conn, "erase", {})
            await delete_user_objects(store, owner_user_id=user_id)
            await users_repo.delete_user(conn, user_id)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) in _LOCK_SQLSTATES:
            raise ErasureBusyError from exc
        raise
