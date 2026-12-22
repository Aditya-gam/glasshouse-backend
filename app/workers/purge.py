"""The scheduled purge (workers.md): hard-deletes what has passed its expiry.

Runs on the owner engine because it has to see every user's rows. W4 adds the retention sweep over
expired items here, as another service call in the same job.
"""

import logging
from typing import Any

from app.db.session import engine as owner_engine
from app.services.deleted_logins import purge_deleted_logins
from app.services.export import purge_expired_bundles
from app.storage.s3 import default_object_store

logger = logging.getLogger(__name__)


async def purge_expired(ctx: dict[Any, Any]) -> None:
    """One sweep; `ctx` is arq's job context. Logs counts only."""
    bundles = await purge_expired_bundles(owner_engine, default_object_store())
    logger.info("purge: %d export bundle(s) deleted", bundles)
    logins = await purge_deleted_logins(owner_engine)
    logger.info("purge: %d deleted login(s) forgotten", logins)
