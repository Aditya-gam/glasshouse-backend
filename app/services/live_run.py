"""A model run that can be stopped while it works (attack, remediation).

An audit takes minutes and an edit test up to two hours. Neither may hold a lock or a transaction
while it waits for a model, or canceling it, deleting the account and the purge would all have to
wait too. So a run works in short transactions of its own:

  1. `claim_run` sets it to `running` and commits.
  2. `LiveRun.check` runs before anything is sent out. It raises once the run was canceled or
     deleted, or a consent it relies on is gone, so at most the request under way finishes.
  3. `LiveRun.saving` is the one transaction that stores results. It locks the run first, like
     account deletion and the purge do, and stores nothing unless `check` would still pass.
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.db.rls import scoped_transaction
from app.repositories import runs as runs_repo
from app.services.consent import Purpose, has_current_consent, require_consent

# `runs.error`, which clients read: why a run failed, where the user can act on it.
RunError = Literal["consent_missing", "consent_outdated", "interrupted"]


class RunStoppedError(Exception):
    """The run is no longer `running`: canceled, closed by the sweep, or gone with its account."""


class LiveRun:
    """A claimed run and the consents it relies on."""

    def __init__(
        self, engine: AsyncEngine, run_id: UUID, user_id: UUID, consents: Sequence[Purpose]
    ) -> None:
        self.id = run_id
        self.user_id = user_id
        self._engine = engine
        self._consents = list(consents)

    def relies_on(self, purpose: Purpose) -> bool:
        return purpose in self._consents

    def transaction(self) -> AbstractAsyncContextManager[AsyncConnection]:
        """A short transaction as the run's owner, for reading what the run works on."""
        return scoped_transaction(self._engine, self.user_id)

    async def rely_on(self, conn: AsyncConnection, purpose: Purpose) -> None:
        """Require one more consent, now and in every check from here on."""
        await require_consent(conn, purpose)
        self._consents.append(purpose)

    async def check(self) -> None:
        """Raise unless the run may go on. Call before anything is sent to a model or geocoder."""
        async with self.transaction() as conn:
            run = await runs_repo.get_run(conn, self.id)
            if run is None or run.status != "running":
                raise RunStoppedError
            await self._require_consents(conn)

    @asynccontextmanager
    async def saving(self) -> AsyncIterator[AsyncConnection]:
        """Complete the run together with the results saved in this block; or raise, saving none."""
        async with self.transaction() as conn:
            if not await runs_repo.set_run_status_where(
                conn, self.id, "succeeded", allowed_from=("running",), finished=True
            ):
                raise RunStoppedError
            await self._require_consents(conn)
            yield conn

    async def _require_consents(self, conn: AsyncConnection) -> None:
        for purpose in self._consents:
            await require_consent(conn, purpose)


async def claim_run(
    engine: AsyncEngine, run_id: UUID, user_id: UUID, *, optional: Sequence[Purpose] = ()
) -> LiveRun | None:
    """Set a queued run to `running`, committed on return; None if there is nothing to run.

    Raises without `self_audit` consent. Of the `optional` purposes, the run relies on those that
    are in force now.

    The queue runs a job again when its worker died, and then finds the run `running`. Starting over
    would pay for the same model calls twice, so the run fails and the user decides.
    """
    async with scoped_transaction(engine, user_id) as conn:
        if await runs_repo.set_run_status_where(conn, run_id, "running", allowed_from=("queued",)):
            await require_consent(conn, "self_audit")
            granted = [purpose for purpose in optional if await has_current_consent(conn, purpose)]
            return LiveRun(engine, run_id, user_id, ["self_audit", *granted])
        interrupted: RunError = "interrupted"
        await runs_repo.set_run_status_where(
            conn, run_id, "failed", allowed_from=("running",), finished=True, error=interrupted
        )
        return None


async def fail_run(
    engine: AsyncEngine, run_id: UUID, user_id: UUID, *, error: RunError | None = None
) -> None:
    """Mark the run failed unless it already ended; a canceled run stays canceled."""
    async with scoped_transaction(engine, user_id) as conn:
        await runs_repo.set_run_status_where(
            conn, run_id, "failed", allowed_from=("queued", "running"), finished=True, error=error
        )


async def fail_abandoned_runs(owner_engine: AsyncEngine, *, older_than: timedelta) -> int:
    """Fail every user's model runs that no job will finish any more; returns how many."""
    interrupted: RunError = "interrupted"
    async with owner_engine.begin() as conn:
        return await runs_repo.fail_abandoned_model_runs(
            conn, older_than=older_than, error=interrupted
        )
