"""arq `WorkerSettings` + the API's enqueue pool (workers.md).

`arq app.workers.queue.WorkerSettings` (CLAUDE.md) runs the stage workers over Redis. Enqueue is
idempotent via the arq `_job_id` (set to the run id); status transitions + retries-with-backoff are
arq's, the dead-letter is its terminal-failure list. The scheduled jobs run once per due time
however many workers there are.
"""

from typing import Any

from arq import create_pool, cron
from arq.connections import ArqRedis, RedisSettings
from arq.worker import func

from app.core.config import get_redis_settings
from app.db.crypto import get_master_key
from app.gateway.slots import assert_gateway_safe
from app.workers.attack import ATTACK_TIMEOUT_SECONDS, attack_run
from app.workers.export import EXPORT_TIMEOUT_SECONDS, export_run
from app.workers.ingestion import (
    INGESTION_MAX_TRIES,
    INGESTION_TIMEOUT_SECONDS,
    ingestion_run,
    staging_sweep,
)
from app.workers.model_job import abandoned_run_sweep
from app.workers.purge import purge_expired
from app.workers.remediation import REMEDIATION_TIMEOUT_SECONDS, remediation_run


def _redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(get_redis_settings().redis_url)


async def create_arq_pool() -> ArqRedis:
    """The enqueue pool the API holds (created at app startup, closed at shutdown)."""
    return await create_pool(_redis_settings())


async def _startup(ctx: dict[Any, Any]) -> None:
    """arq startup hook: the worker exits here on a bad master key or an unsafe gateway."""
    get_master_key()
    assert_gateway_safe()


class WorkerSettings:
    """arq worker entrypoint — each function is a thin wrapper that calls its service."""

    functions = [
        func(attack_run, timeout=ATTACK_TIMEOUT_SECONDS),
        func(remediation_run, timeout=REMEDIATION_TIMEOUT_SECONDS),
        func(ingestion_run, timeout=INGESTION_TIMEOUT_SECONDS, max_tries=INGESTION_MAX_TRIES),
        func(export_run, timeout=EXPORT_TIMEOUT_SECONDS),
    ]
    on_startup = _startup
    cron_jobs = [  # hourly
        cron(staging_sweep, minute=17),
        cron(abandoned_run_sweep, minute=32),
        cron(purge_expired, minute=47),
    ]
    redis_settings = _redis_settings()
    max_tries = 3  # retries-with-backoff, then dead-letter (run-lifecycle.md)
    # Nobody reads results, and a kept one could outlive the account it is about. arq also ignores a
    # job id whose result it still holds, so a repeated export request could not recover its run.
    keep_result = 0
