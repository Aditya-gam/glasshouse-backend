"""The `attack` arq task → `services/inference` (workers.md: thin wrapper, no logic in workers).

Builds the real dependencies and executes the pre-created run. Consent and the run's status are
checked again when it starts, before every request that leaves the app, and when it saves. Secrets
never travel through the queue: the worker resolves the master key locally (env/KMS).
"""

from typing import Any
from uuid import UUID

from app.db import crypto
from app.db.session import app_engine
from app.gateway.client import GatewayClient
from app.retrieval.embedder import default_embedder
from app.retrieval.pii import default_pii_detector
from app.services.geocoding import CheckedGeocoder, default_geocoder
from app.services.inference import execute_attack_run
from app.services.live_run import LiveRun
from app.services.occupation import GatewayOccupationJudge
from app.workers.model_job import run_model_job

# A few model calls, each of which may take minutes.
_DEADLINE_SECONDS = 1800
# Later than ours: arq's own timeout cancels the task, so the run would be closed only by the sweep.
ATTACK_TIMEOUT_SECONDS = _DEADLINE_SECONDS + 60


async def attack_run(ctx: dict[Any, Any], run_id: str, owner_user_id: str) -> None:
    """Execute a queued attack run; `ctx` is arq's job context. No content/secrets are logged."""

    async def work(run: LiveRun) -> None:
        gateway = GatewayClient(before_request=run.check)
        await execute_attack_run(
            run,
            gateway,
            default_embedder(),
            default_pii_detector(),
            CheckedGeocoder(default_geocoder(), run.check),
            master_key=crypto.get_master_key(),  # resolved locally, never carried in the job
            judge=GatewayOccupationJudge(gateway),
        )

    await run_model_job(
        app_engine,
        UUID(run_id),
        UUID(owner_user_id),
        optional=("art9_inference",),
        deadline_seconds=_DEADLINE_SECONDS,
        work=work,
    )
