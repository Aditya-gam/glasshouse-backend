"""arq `WorkerSettings` + the API's enqueue pool (workers.md).

`arq app.workers.queue.WorkerSettings` (CLAUDE.md) runs the stage workers over Redis. Enqueue is
idempotent via the arq `_job_id` (set to the run id); status transitions + retries-with-backoff are
arq's, the dead-letter is its terminal-failure list. The two scheduled jobs run once per due time
however many workers there are.
"""

from typing import Any

from arq import create_pool, cron
from arq.connections import ArqRedis, RedisSettings
from arq.worker import func

from app.core.config import get_redis_settings
from app.db.crypto import get_master_key
from app.workers.attack import attack_run
from app.workers.export import EXPORT_TIMEOUT_SECONDS, export_run
from app.workers.ingestion import (
    INGESTION_MAX_TRIES,
    INGESTION_TIMEOUT_SECONDS,
    ingestion_run,
    staging_sweep,
)
from app.workers.purge import purge_expired
from app.workers.remediation import remediation_run


def _redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(get_redis_settings().redis_url)


async def create_arq_pool() -> ArqRedis:
    """The enqueue pool the API holds (created at app startup, closed at shutdown)."""
    return await create_pool(_redis_settings())


async def _check_keys(ctx: dict[Any, Any]) -> None:
    """arq startup hook: the worker exits here if the master key is missing or malformed."""
    get_master_key()


class WorkerSettings:
    """arq worker entrypoint — each function is a thin wrapper that calls its service."""

    functions = [
        attack_run,
        remediation_run,
        func(ingestion_run, timeout=INGESTION_TIMEOUT_SECONDS, max_tries=INGESTION_MAX_TRIES),
        func(export_run, timeout=EXPORT_TIMEOUT_SECONDS),
    ]
    cron_jobs = [cron(staging_sweep, minute=17), cron(purge_expired, minute=47)]  # hourly
    redis_settings = _redis_settings()
    on_startup = _check_keys
    max_tries = 3  # retries-with-backoff, then dead-letter (run-lifecycle.md)
    # Nobody reads results, and a kept one could outlive the account it is about. arq also ignores a
    # job id whose result it still holds, so a repeated export request could not recover its run.
    keep_result = 0
