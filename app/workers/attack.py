"""The `attack` arq task → `services/inference` (workers.md: thin wrapper, no logic in workers).

Opens an RLS-scoped session on the app role, **re-checks consent** (revocation is immediate, so the
gate runs at execution too, not only at enqueue), builds the real dependencies, and executes the
pre-created run. Secrets never travel through the queue — the worker resolves the master key locally
(env/KMS). On failure the run is marked terminal; non-consent failures end the job with `JobFailed`.
"""

import asyncio
import logging
from typing import Any
from uuid import UUID

from app.db import crypto
from app.db.rls import set_rls_context
from app.db.session import app_engine
from app.gateway.client import GatewayClient
from app.repositories import runs as runs_repo
from app.retrieval.embedder import default_embedder
from app.retrieval.pii import default_pii_detector
from app.services.consent import (
    ConsentRequiredError,
    has_special_category_consent,
    require_consent,
)
from app.services.geocoding import default_geocoder
from app.services.inference import execute_attack_run
from app.services.occupation import GatewayOccupationJudge
from app.workers.errors import JobFailed

logger = logging.getLogger(__name__)

# A few model calls, each of which may take minutes.
_DEADLINE_SECONDS = 1800
# Later than ours: arq's own timeout cancels the task, which would leave the run open for good.
ATTACK_TIMEOUT_SECONDS = _DEADLINE_SECONDS + 60


async def attack_run(ctx: dict[Any, Any], run_id: str, owner_user_id: str) -> None:
    """Execute a queued attack run; `ctx` is arq's job context. No content/secrets are logged."""
    run_uuid, owner_uuid = UUID(run_id), UUID(owner_user_id)
    master_key = crypto.get_master_key()  # resolved locally — never carried in the job payload
    gateway = GatewayClient()
    failure: str | None = None
    async with app_engine.connect() as conn:
        try:
            async with asyncio.timeout(_DEADLINE_SECONDS), conn.begin():
                await set_rls_context(conn, owner_uuid)
                run = await runs_repo.get_run(conn, run_uuid)
                if run is None or run.status == "canceled":
                    return  # canceled before pickup (or gone) — honor the cancellation, do nothing
                await require_consent(conn, "self_audit")  # revocation is immediate → re-check here
                allow_art9 = await has_special_category_consent(conn)
                await execute_attack_run(
                    conn,
                    run_uuid,
                    gateway,
                    default_embedder(),
                    default_pii_detector(),
                    default_geocoder(),
                    owner_user_id=owner_uuid,
                    master_key=master_key,
                    allow_special_category=allow_art9,
                    judge=GatewayOccupationJudge(gateway),
                )
        except ConsentRequiredError:
            logger.warning("attack run %s blocked: consent revoked", run_id)
            await _mark_failed(owner_uuid, run_uuid)  # terminal, not retried
        except Exception as exc:
            failure = type(exc).__name__  # the type only: the error itself can hold content
        # Outside the handler, so an error raised from here on can't carry the original along.
        if failure is not None:
            logger.error("attack run %s failed: %s", run_id, failure)
            await _mark_failed(owner_uuid, run_uuid)
            raise JobFailed(failure)


async def _mark_failed(owner_uuid: UUID, run_uuid: UUID) -> None:
    """Mark the run failed on a new connection: a deadline may have cut the work one mid-query.

    Only from queued/running — a run canceled in the meantime stays canceled.
    """
    async with app_engine.begin() as conn:
        await set_rls_context(conn, owner_uuid)
        await runs_repo.set_run_status_where(
            conn, run_uuid, "failed", allowed_from=("queued", "running"), finished=True
        )
