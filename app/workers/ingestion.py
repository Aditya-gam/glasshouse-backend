"""The `ingestion` arq task → `services/imports` (workers.md: thin wrapper, no logic in workers).

The job carries ids only. arq retries nothing but its own `Retry`, and it logs any other exception
in full and stores it in Redis, so this task never lets one out: a failure is recorded on the run
and logged by type alone.

arq can also end a job without running any of our cleanup: a killed worker uses up the attempts, a
job expires, Redis loses it. `staging_sweep` closes those runs and deletes what they left staged.
"""

import asyncio
import logging
from datetime import timedelta
from typing import Any
from uuid import UUID

from arq import Retry

from app.db import crypto
from app.db.session import app_engine
from app.db.session import engine as owner_engine
from app.retrieval.embedder import default_embedder
from app.services import imports as imports_service
from app.storage.s3 import default_object_store

logger = logging.getLogger(__name__)

INGESTION_MAX_TRIES = 3
# Embedding is CPU-bound: tens of thousands of comments take far longer than arq's 5-minute default.
_PROCESS_TIMEOUT_SECONDS = 3600
# Later than ours: when arq's own timeout fires, the task is cancelled before it can clean up.
INGESTION_TIMEOUT_SECONDS = _PROCESS_TIMEOUT_SECONDS + 300
_RETRY_DELAY_SECONDS = 30
# Longer than a job can take with all its attempts and some time in the queue.
_STRANDED_AFTER = timedelta(hours=6)


async def ingestion_run(ctx: dict[Any, Any], run_id: str, owner_user_id: str) -> None:
    """Process one uploaded export; `ctx` is arq's job context."""
    user_id, run_uuid = UUID(owner_user_id), UUID(run_id)
    time_limit = asyncio.timeout(_PROCESS_TIMEOUT_SECONDS)
    try:
        async with time_limit:
            failure = await imports_service.process_import(
                app_engine,
                default_object_store(),
                default_embedder(),
                user_id=user_id,
                run_id=run_uuid,
                master_key=crypto.get_master_key(),  # resolved locally, never carried in the job
            )
        if failure is not None:
            logger.warning("ingestion run %s failed: %s", run_id, failure)
    except Exception as exc:
        attempt: int = ctx["job_try"]
        logger.error("ingestion run %s attempt %d failed: %s", run_id, attempt, type(exc).__name__)
        # An export that ran out of time would only run out of it again.
        if attempt < INGESTION_MAX_TRIES and not time_limit.expired():
            raise Retry(defer=_RETRY_DELAY_SECONDS * attempt) from None
        await _close(user_id, run_uuid)


async def staging_sweep(ctx: dict[Any, Any]) -> None:
    """Cron: fail the imports that no job will finish and delete their staged uploads."""
    try:
        stranded = await imports_service.list_stranded_uploads(
            owner_engine, older_than=_STRANDED_AFTER
        )
    except Exception as exc:
        logger.error("staging sweep failed: %s", type(exc).__name__)
        return
    for user_id, run_id in stranded:
        await _close(user_id, run_id)
    if stranded:
        logger.info("staging sweep: %d upload(s)", len(stranded))


async def _close(user_id: UUID, run_id: UUID) -> None:
    """Fail the run unless it already ended, and delete its staged upload."""
    try:
        await imports_service.fail_import(app_engine, user_id=user_id, run_id=run_id)
        await imports_service.discard_staged_upload(
            app_engine, default_object_store(), user_id=user_id, run_id=run_id
        )
    except Exception as exc:  # the import still points at the object: the next sweep retries
        logger.error("ingestion run %s cleanup failed: %s", run_id, type(exc).__name__)
