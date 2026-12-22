"""The `export` arq task → `services/export` (workers.md: thin wrapper, no logic in workers).

The queue carries ids only; the master key is resolved here. An export needs no consent (the reason
is in the service), so unlike the other run types there is no consent gate to re-check.
"""

import asyncio
import logging
from typing import Any
from uuid import UUID

from app.core.config import get_export_settings
from app.db import crypto
from app.db.rls import scoped_transaction
from app.db.session import app_engine
from app.db.session import engine as owner_engine
from app.repositories import runs as runs_repo
from app.services.export import execute_export_run
from app.storage.s3 import default_object_store
from app.workers.errors import JobFailed

logger = logging.getLogger(__name__)

# Everyone must be able to get their data, however much there is, so this is far above need: 200,000
# posts take about a minute on a laptop, nearly all of it decryption.
_DEADLINE_SECONDS = 3600
# Later than ours: when arq's own timeout fires, the task is cancelled before it can mark the run.
EXPORT_TIMEOUT_SECONDS = _DEADLINE_SECONDS + 300


async def export_run(ctx: dict[Any, Any], run_id: str, owner_user_id: str) -> None:
    """Execute a queued export run; `ctx` is arq's job context. No content or keys are logged."""
    run_uuid, owner_uuid = UUID(run_id), UUID(owner_user_id)
    failure: str | None = None
    try:
        async with asyncio.timeout(_DEADLINE_SECONDS):
            await execute_export_run(
                app_engine,
                owner_engine,
                default_object_store(),
                run_id=run_uuid,
                user_id=owner_uuid,
                master_key=crypto.get_master_key(),
                ttl_hours=get_export_settings().ttl_hours,
            )
    except Exception as exc:
        failure = type(exc).__name__  # the type only: the error itself can hold content
    # Outside the handler, so an error raised from here on can't carry the original along.
    if failure is not None:
        logger.error("export run %s failed: %s", run_id, failure)
        async with scoped_transaction(app_engine, owner_uuid) as conn:
            await runs_repo.set_run_status_where(
                conn, run_uuid, "failed", allowed_from=("queued", "running"), finished=True
            )
        raise JobFailed(failure)
