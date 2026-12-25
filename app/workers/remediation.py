"""The `remediation` arq task → `services/remediation` (workers.md: thin wrapper, no logic here).

Mirrors the attack worker: builds the real dependencies and executes the pre-created run, which
proves + persists one advise-only remediation. Consent and the run's status are checked again when
it starts, before every request that leaves the app, and when it saves.
"""

import logging
from typing import Any
from uuid import UUID

from app.db import crypto
from app.db.session import app_engine
from app.gateway.client import GatewayClient
from app.retrieval.embedder import default_embedder
from app.retrieval.pii import default_pii_detector
from app.services.geocoding import CheckedGeocoder, default_geocoder
from app.services.live_run import LiveRun
from app.services.occupation import GatewayOccupationJudge
from app.services.remediation import execute_remediation_run
from app.workers.model_job import run_model_job

logger = logging.getLogger(__name__)

# Some 60 to 120 model calls, one after the other.
_DEADLINE_SECONDS = 7200
# Later than ours: arq's own timeout cancels the task, so the run would be closed only by the sweep.
REMEDIATION_TIMEOUT_SECONDS = _DEADLINE_SECONDS + 60


async def remediation_run(
    ctx: dict[Any, Any],
    run_id: str,
    owner_user_id: str,
    inference_id: str,
    decoy: bool = False,
) -> None:
    """Execute a queued remediation run; `ctx` is arq's job context. No content/secrets logged."""

    async def work(run: LiveRun) -> None:
        if decoy and not run.relies_on("decoy"):
            # no longer in force since the enqueue → truthful options only.
            logger.info("remediation %s: decoy consent absent — truthful only", run_id)
        gateway = GatewayClient(before_request=run.check)
        await execute_remediation_run(
            run,
            gateway,
            default_embedder(),
            default_pii_detector(),
            CheckedGeocoder(default_geocoder(), run.check),
            master_key=crypto.get_master_key(),  # resolved locally, never carried in the job
            target_inference_id=UUID(inference_id),
            judge=GatewayOccupationJudge(gateway),
        )

    await run_model_job(
        app_engine,
        UUID(run_id),
        UUID(owner_user_id),
        optional=("decoy",) if decoy else (),
        deadline_seconds=_DEADLINE_SECONDS,
        work=work,
    )
