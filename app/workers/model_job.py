"""What the `attack` and `remediation` tasks share: how a model run is claimed and how it ends."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.session import engine as owner_engine
from app.services.consent import ConsentOutdatedError, ConsentRequiredError, Purpose
from app.services.live_run import (
    LiveRun,
    RunError,
    RunStoppedError,
    claim_run,
    fail_abandoned_runs,
    fail_run,
)
from app.workers.errors import JobFailed

logger = logging.getLogger(__name__)

# Longer than the longest job and some time in the queue.
_ABANDONED_AFTER = timedelta(hours=6)


async def run_model_job(
    engine: AsyncEngine,
    run_id: UUID,
    user_id: UUID,
    *,
    optional: Sequence[Purpose],
    deadline_seconds: float,
    work: Callable[[LiveRun], Awaitable[None]],
) -> None:
    """Claim the run and do `work`, which saves the results; every other end is recorded here.

    A run stopped by its user ends quietly. A failure ends the job with `JobFailed`.
    """
    failure: str | None = None
    error: RunError | None = None
    try:
        async with asyncio.timeout(deadline_seconds):
            run = await claim_run(engine, run_id, user_id, optional=optional)
            if run is not None:
                await work(run)
        return
    except RunStoppedError:
        logger.info("run %s stopped: canceled or deleted", run_id)
        return
    except ConsentRequiredError as exc:
        error = "consent_outdated" if isinstance(exc, ConsentOutdatedError) else "consent_missing"
        logger.warning("run %s stopped: %s", run_id, error)
    except Exception as exc:
        failure = type(exc).__name__  # the type only: the error itself can hold content
        logger.error("run %s failed: %s", run_id, failure)
    # Outside the handlers, so an error raised from here on can't carry the original along.
    await fail_run(engine, run_id, user_id, error=error)
    if failure is not None:
        raise JobFailed(failure)


async def abandoned_run_sweep(ctx: dict[Any, Any]) -> None:
    """Cron: fail the model runs whose job was lost; `ctx` is arq's job context.

    A run whose worker died is usually closed by the queue running its job again (`claim_run`).
    This covers a job that never comes back: Redis lost it, or it was never enqueued.
    """
    closed = await fail_abandoned_runs(owner_engine, older_than=_ABANDONED_AFTER)
    if closed:
        logger.warning("%d abandoned run(s) marked failed", closed)
