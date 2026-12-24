"""FastAPI application entrypoint."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from scalar_fastapi import get_scalar_api_reference
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import register_error_handlers
from app.api.v1 import (
    account,
    connectors,
    evals,
    imports,
    inferences,
    remediations,
    runs,
    webhooks,
)
from app.api.v1.schemas import Problem
from app.core.config import (
    get_app_settings,
    get_auth_settings,
    get_cors_settings,
    get_gateway_settings,
)
from app.db.crypto import get_master_key
from app.db.session import dispose_engines, get_session
from app.gateway.slots import assert_no_provider_keys, assert_slot_separation
from app.services.deleted_logins import get_hash_key


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Process-lifetime resources; no start on a bad key or a gateway-separation violation."""
    get_master_key()
    auth = get_auth_settings()
    if auth.clerk_jwks_url or auth.clerk_webhook_secret:
        # Needed for every Clerk sign-up and deletion: find out now, not when someone tries one.
        get_hash_key()
    assert_no_provider_keys(get_app_settings().environment)
    assert_slot_separation(get_gateway_settings().gateway_profile)
    # The arq enqueue pool is created lazily on first use (deps.get_arq_pool) so startup never
    # blocks on Redis — the app (and the contract test's in-process ASGI) boots without it.
    app.state.arq_pool = None
    yield
    if app.state.arq_pool is not None:
        await app.state.arq_pool.aclose()
    await dispose_engines()


app = FastAPI(title="Glasshouse", lifespan=lifespan)
register_error_handlers(app)

# Browser CORS for the Next.js frontend. Explicit allowlist (env-configurable) — required for the
# generated client + TanStack Query calls from the app origin; credentials on for cookie/bearer.
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_settings().allow_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Location"],
)

# Every route can surface the one problem+json error shape; documenting it keeps the contract
# conformant (incl. the 501 contract-first stubs). Content type is application/problem+json.
_PROBLEM_RESPONSE = {"model": Problem, "content": {"application/problem+json": {}}}
_COMMON_RESPONSES: dict[int | str, dict[str, object]] = {
    400: _PROBLEM_RESPONSE,
    401: _PROBLEM_RESPONSE,
    404: _PROBLEM_RESPONSE,
    422: _PROBLEM_RESPONSE,
    501: _PROBLEM_RESPONSE,
}
for _router in (
    runs.router,
    imports.router,
    connectors.router,
    inferences.router,
    remediations.router,
    evals.router,
    account.router,
    webhooks.router,
):
    app.include_router(_router, responses=_COMMON_RESPONSES)


@app.get("/scalar", include_in_schema=False)
async def scalar_docs() -> HTMLResponse:
    """Interactive API reference (Scalar), rendered from the OpenAPI schema."""
    return get_scalar_api_reference(
        openapi_url=app.openapi_url or "/openapi.json",
        title=app.title,
    )


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    """Liveness probe — used by the container HEALTHCHECK and the load balancer."""
    settings = get_app_settings()
    return {"status": "ok", "app": settings.app_name, "env": settings.environment}


@app.get("/readyz")
async def readyz(session: Annotated[AsyncSession, Depends(get_session)]) -> dict[str, str]:
    """Readiness probe — verifies the database is reachable."""
    await session.execute(text("SELECT 1"))
    return {"status": "ready"}
