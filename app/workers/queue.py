"""arq `WorkerSettings` + the API's enqueue pool (workers.md).

`arq app.workers.queue.WorkerSettings` (CLAUDE.md) runs the stage workers over Redis. Enqueue is
idempotent via the arq `_job_id` (set to the run id); status transitions + retries-with-backoff are
arq's, the dead-letter is its terminal-failure list. `purge_expired` runs on a schedule, once per
due time however many workers there are.
"""

from arq import create_pool, cron
from arq.connections import ArqRedis, RedisSettings
from arq.worker import func

from app.core.config import get_redis_settings
from app.workers.attack import attack_run
from app.workers.export import export_run
from app.workers.purge import purge_expired
from app.workers.remediation import remediation_run


def _redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(get_redis_settings().redis_url)


async def create_arq_pool() -> ArqRedis:
    """The enqueue pool the API holds (created at app startup, closed at shutdown)."""
    return await create_pool(_redis_settings())


class WorkerSettings:
    """arq worker entrypoint — each function is a thin wrapper that calls its service."""

    # keep_result=0: arq ignores a job id whose result it still holds, and a repeated export request
    # enqueues a pending run again under the same id to recover it.
    functions = [attack_run, remediation_run, func(export_run, keep_result=0)]
    cron_jobs = [cron(purge_expired, minute=17)]  # hourly, off the busy top of the hour
    redis_settings = _redis_settings()
    max_tries = 3  # retries-with-backoff, then dead-letter (run-lifecycle.md)
