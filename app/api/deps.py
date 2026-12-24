"""Request-scoped dependencies.

  - `get_current_user` — verifies the Clerk Bearer JWT (M0.6) and resolves the internal user;
    a non-prod `X-Dev-User-Id` header is the local fallback.
  - `get_scoped_session` — opens a connection on the non-superuser app role, sets the RLS
    context (M0.5), commits at the edge.
  - `get_gateway_client` — the model egress; M1.5 points it at the LiteLLM Proxy.
Fail closed: a missing/invalid user → 401, a missing master key → 500 (never proceed unscoped).
"""

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from arq.connections import ArqRedis
from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth import clerk
from app.core.config import get_app_settings
from app.core.keys import InvalidKeyError
from app.db import crypto
from app.db.rls import set_rls_context
from app.db.session import app_engine
from app.db.session import engine as owner_engine
from app.gateway.client import GatewayClient
from app.repositories.users import get_user_id_by_clerk_id
from app.storage.base import ObjectStore
from app.storage.s3 import default_object_store

_bearer = HTTPBearer(auto_error=False, description="Clerk session JWT")

# The dev header is a non-prod fallback (no Clerk JWT). Honoured ONLY in non-prod environments
# so it can never become a production auth bypass — fail closed everywhere else.
_DEV_AUTH_ENVIRONMENTS = frozenset({"local", "dev", "test"})


def get_app_engine() -> AsyncEngine:
    """The RLS-enforced app-role engine (overridden in tests with the test container engine)."""
    return app_engine


def get_owner_engine() -> AsyncEngine:
    """The owner engine — used to resolve the internal user id before the RLS context is set."""
    return owner_engine


async def find_current_user(
    engine: Annotated[AsyncEngine, Depends(get_owner_engine)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)] = None,
    x_dev_user_id: Annotated[UUID | None, Header()] = None,
) -> UUID | None:
    """Resolve the request's user — Clerk Bearer JWT, with the dev header as a non-prod fallback.

    None when the token is valid but the user has no row: not mirrored yet, or already erased. Only
    account deletion treats that as success; everything else uses `get_current_user`.
    """
    if credentials is not None:
        try:
            claims = clerk.verify_token(credentials.credentials)
        except clerk.AuthError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token"
            ) from None
        async with engine.connect() as conn:
            return await get_user_id_by_clerk_id(conn, claims.clerk_user_id)

    if get_app_settings().environment in _DEV_AUTH_ENVIRONMENTS and x_dev_user_id is not None:
        return x_dev_user_id
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail="missing or invalid credentials"
    )


async def get_current_user(
    user_id: Annotated[UUID | None, Depends(find_current_user)],
) -> UUID:
    """The request's user; 401 if they have no row."""
    if user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="unknown user")
    return user_id


def get_master_key() -> str:
    """The field-encryption master key (via the crypto KMS-unwrap seam); 500 if it is not valid."""
    try:
        return crypto.get_master_key()
    except InvalidKeyError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="server misconfigured"
        ) from None


def get_gateway_client() -> GatewayClient:
    """The model egress (Ollama for the tracer; M1.5 → LiteLLM Proxy)."""
    return GatewayClient()


def get_object_store() -> ObjectStore:
    """The encrypted-object store (overridden in tests with the container's store)."""
    return default_object_store()


async def get_arq_pool(request: Request) -> ArqRedis:
    """The arq enqueue pool — created lazily on first use + cached; 503 if Redis is unreachable.

    Lazy (not at startup) so the app boots without Redis and the contract test's in-process ASGI
    never connects to it (tests override this dependency with a fake).
    """
    pool = getattr(request.app.state, "arq_pool", None)
    if pool is None:
        from app.workers.queue import create_arq_pool

        try:
            pool = await create_arq_pool()
        except Exception as exc:  # Redis down → surface a clean 503, never a 500
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="queue unavailable"
            ) from exc
        request.app.state.arq_pool = pool
    return pool


async def get_scoped_session(
    user_id: Annotated[UUID, Depends(get_current_user)],
    engine: Annotated[AsyncEngine, Depends(get_app_engine)],
) -> AsyncIterator[AsyncConnection]:
    """A request-scoped connection bound to the user's RLS context; commits at the edge."""
    async with engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        yield conn


async def get_public_session(
    engine: Annotated[AsyncEngine, Depends(get_app_engine)],
) -> AsyncIterator[AsyncConnection]:
    """A read-only app-role connection with NO user and NO RLS context — for the public eval reads.

    The eval/calibration numbers are non-personal (Job 1 credibility), so these endpoints carry no
    auth and set no `app.user_id` GUC. The reads touch only the non-tenant `eval_results` /
    `calibration` tables (no RLS policy); the newest eval run is resolved via the
    `latest_eval_run_id()` SECURITY DEFINER helper, so `runs` RLS is never in the path. Read-only —
    no transaction/commit needed.
    """
    async with engine.connect() as conn:
        yield conn
