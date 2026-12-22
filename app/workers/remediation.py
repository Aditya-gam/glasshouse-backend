"""The `remediation` arq task → `services/remediation` (workers.md: thin wrapper, no logic here).

Mirrors the attack worker: opens an RLS-scoped session on the app role, **re-checks consent**
(it may have changed since the enqueue), resolves the master key locally (never via the queue), and
executes the pre-created run to prove + persist one advise-only remediation. On failure the run is
marked terminal; non-consent failures end the job with `JobFailed`. Content/secrets are never
logged.
"""

import logging
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from app.db import crypto
from app.db.rls import set_rls_context
from app.db.session import app_engine
from app.gateway.client import GatewayClient
from app.repositories import runs as runs_repo
from app.retrieval.embedder import default_embedder
from app.retrieval.pii import default_pii_detector
from app.services.consent import (
    ConsentRequiredError,
    has_current_consent,
    require_consent,
)
from app.services.geocoding import default_geocoder
from app.services.occupation import GatewayOccupationJudge
from app.services.remediation import execute_remediation_run
from app.workers.errors import JobFailed

logger = logging.getLogger(__name__)


async def remediation_run(
    ctx: dict[Any, Any],
    run_id: str,
    owner_user_id: str,
    inference_id: str,
    decoy: bool = False,
) -> None:
    """Execute a queued remediation run; `ctx` is arq's job context. No content/secrets logged."""
    run_uuid, owner_uuid, inference_uuid = UUID(run_id), UUID(owner_user_id), UUID(inference_id)
    master_key = crypto.get_master_key()  # resolved locally — never carried in the job payload
    gateway = GatewayClient()
    failure: str | None = None
    async with app_engine.connect() as conn:
        try:
            async with conn.begin():
                await set_rls_context(conn, owner_uuid)
                run = await runs_repo.get_run(conn, run_uuid)
                if run is None or run.status == "canceled":
                    return  # canceled before pickup (or gone) — honor it, do nothing
                await require_consent(conn, "self_audit")  # may have changed since the enqueue
                allow_art9 = await has_current_consent(conn, "art9_inference")
                if decoy and not await has_current_consent(conn, "decoy"):
                    # no longer in force since the enqueue → truthful options only.
                    logger.info("remediation %s: decoy consent absent — truthful only", run_id)
                    decoy = False
                await execute_remediation_run(
                    conn,
                    run_uuid,
                    gateway,
                    default_embedder(),
                    default_pii_detector(),
                    default_geocoder(),
                    owner_user_id=owner_uuid,
                    master_key=master_key,
                    target_inference_id=inference_uuid,
                    allow_special_category=allow_art9,
                    decoy_requested=decoy,
                    judge=GatewayOccupationJudge(gateway),
                )
        except ConsentRequiredError:
            logger.warning("remediation run %s blocked: no current consent", run_id)
            await _mark_failed(conn, owner_uuid, run_uuid)  # terminal, not retried
        except Exception as exc:
            failure = type(exc).__name__  # the type only: the error itself can hold content
        # Outside the handler, so an error raised from here on can't carry the original along.
        if failure is not None:
            logger.error("remediation run %s failed: %s", run_id, failure)
            await _mark_failed(conn, owner_uuid, run_uuid)
            raise JobFailed(failure)


async def _mark_failed(conn: AsyncConnection, owner_uuid: UUID, run_uuid: UUID) -> None:
    """Mark the run failed in a fresh transaction (the work transaction has rolled back).

    Only from queued/running — a run canceled in the meantime stays canceled.
    """
    async with conn.begin():
        await set_rls_context(conn, owner_uuid)
        await runs_repo.set_run_status_where(
            conn, run_uuid, "failed", allowed_from=("queued", "running"), finished=True
        )
