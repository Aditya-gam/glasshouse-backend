"""Content retention (W4, write-paths D8): imported content is deleted when its window ends.

The consent text promises "Your imported content is deleted after 180 days; findings are kept until
you delete your account". `repositories/retention` lists every place the content is copied to.

`users.retention = 'discard'` (delete right after a run) is only stored so far; W7 applies it. Until
then both settings mean the same window.
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import get_retention_settings
from app.repositories import retention as retention_repo
from app.repositories import users as users_repo

logger = logging.getLogger(__name__)

_LOCK_WAIT_MS = 2_000


def content_expiry() -> datetime:
    """When content stored now has to be gone."""
    return datetime.now(UTC) + timedelta(days=get_retention_settings().retention_days)


async def purge_expired_content(owner_engine: AsyncEngine) -> int:
    """Delete everyone's expired posts and the copies of their text; returns how many posts went.

    One transaction per user, so one failure doesn't stop the rest. A user for whom a job is saving
    results is skipped after `_LOCK_WAIT_MS` and picked up by the next sweep.
    """
    async with owner_engine.begin() as conn:
        undated = await retention_repo.date_undated_content(
            conn, retention_days=get_retention_settings().retention_days
        )
        if undated:
            logger.warning("%d post(s) were stored without an expiry date", undated)
        users = await retention_repo.list_users_with_expired_content(conn)
    purged = 0
    for user_id in users:
        deleted = 0
        try:
            async with owner_engine.begin() as conn:
                if await users_repo.lock_account(conn, user_id, wait_ms=_LOCK_WAIT_MS):
                    deleted = await retention_repo.delete_expired_content(conn, user_id)
        except Exception as exc:
            logger.error("content of user %s not purged: %s", user_id, type(exc).__name__)
        else:  # counted only once it is committed
            purged += deleted
    return purged
