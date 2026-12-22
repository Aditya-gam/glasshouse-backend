"""Clerk webhook handling — Svix-verified, idempotent user sync (webhooks.md).

Verify the Svix signature before processing, then mirror user.created/updated into the users table;
user.deleted erases the user. Svix retries and does not keep order, and a late event must not bring
back someone who was erased: only user.created may create a row, and not for a deleted login.
Membership/org sync is a follow-up.
"""

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine
from svix.webhooks import Webhook, WebhookVerificationError

from app.core.config import get_auth_settings
from app.repositories.users import get_user_id_by_clerk_id, update_user_email, upsert_user
from app.services.deleted_logins import is_deleted_login, remember_deleted_login
from app.services.erasure import erase_user
from app.storage.base import ObjectStore

logger = logging.getLogger(__name__)


class WebhookError(Exception):
    """Invalid/unverifiable webhook — mapped to 400 at the edge."""


def verify_clerk_webhook(payload: bytes, headers: dict[str, str]) -> dict[str, Any]:
    """Verify the Svix signature and return the parsed event; raise WebhookError if invalid."""
    secret = get_auth_settings().clerk_webhook_secret
    if not secret:
        raise WebhookError("Clerk webhook secret is not configured")
    try:
        event: dict[str, Any] = Webhook(secret).verify(payload, headers)
    except (WebhookVerificationError, ValueError, KeyError) as exc:
        # Wrong signature, malformed base64, or missing headers — all reject as unverified.
        raise WebhookError(str(exc)) from exc
    return event


def _primary_email(data: dict[str, Any]) -> str | None:
    emails = data.get("email_addresses") or []
    if not emails:
        return None
    primary_id = data.get("primary_email_address_id")
    for entry in emails:
        if entry.get("id") == primary_id:
            email: str | None = entry.get("email_address")
            return email
    first: str | None = emails[0].get("email_address")
    return first


async def handle_clerk_event(
    engine: AsyncEngine, store: ObjectStore, event: dict[str, Any]
) -> None:
    """Apply a verified Clerk event to the users mirror (idempotent)."""
    event_type = event.get("type")
    data = event.get("data") or {}
    clerk_user_id = data.get("id")
    if not clerk_user_id:
        return
    if event_type == "user.created":
        async with engine.begin() as conn:
            if await is_deleted_login(conn, clerk_user_id):
                logger.info("clerk webhook: ignored 1 user.created event for a deleted login")
                return
            await upsert_user(conn, clerk_user_id, _primary_email(data))
    elif event_type == "user.updated":
        async with engine.begin() as conn:
            await update_user_email(conn, clerk_user_id, _primary_email(data))
    elif event_type == "user.deleted":
        # Remembered even if there is no such user: this event can overtake user.created. Before the
        # lookup, so that a creation under way is either found below or refused.
        async with engine.begin() as conn:
            await remember_deleted_login(conn, clerk_user_id)
        async with engine.connect() as conn:
            user_id = await get_user_id_by_clerk_id(conn, clerk_user_id)
        if user_id is not None:  # None after `DELETE /v1/account`, or on a repeated delivery
            await erase_user(engine, store, user_id)
