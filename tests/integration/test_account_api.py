"""W1 — consent grant/revoke + GET /v1/account, end to end on the real schema.

Real Alembic schema, app role + RLS; the arq pool is faked (no Redis). Proves the write path behind
the consent gate: grant → a run is accepted, revoke → it is refused; every change writes exactly one
audit event in the same transaction; a stale policy version is a 409 that writes nothing; and one
user can neither see nor change another's consents — RLS and the app-layer check proven separately.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from starlette.types import Message, Receive, Scope, Send
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.api.deps import get_app_engine, get_arq_pool
from app.core.config import get_database_settings
from app.db.rls import set_rls_context
from app.main import app
from app.repositories import consents as consents_repo

_VERSION = "2026-10-12"
_ATTACK = {"type": "attack", "params": {}}
_NOT_GRANTED = {"granted": False, "policy_version": None, "granted_at": None}


class _FakePool:
    """Accepts enqueue_job calls (no Redis); the endpoint ignores the returned Job."""

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> object:
        return object()


@pytest.fixture(scope="module")
def account_container() -> Iterator[PostgresContainer]:
    with (
        PostgresContainer(
            image="pgvector/pgvector:pg16",
            username="glasshouse",
            password="glasshouse",
            dbname="glasshouse",
            driver="psycopg",
        ) as container,
        pytest.MonkeyPatch.context() as env,
    ):
        env.setenv("DATABASE_URL", container.get_connection_url(driver="asyncpg"))
        get_database_settings.cache_clear()
        try:
            command.upgrade(Config("alembic.ini"), "head")
        finally:
            get_database_settings.cache_clear()
        yield container


@pytest_asyncio.fixture
async def owner_engine(account_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(account_container.get_connection_url(driver="asyncpg"))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def app_engine(account_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    host = account_container.get_container_host_ip()
    port = account_container.get_exposed_port(5432)
    url = f"postgresql+asyncpg://glasshouse_app:glasshouse_app@{host}:{port}/glasshouse"
    engine = create_async_engine(url)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def client(app_engine: AsyncEngine) -> AsyncIterator[AsyncClient]:
    app.dependency_overrides[get_app_engine] = lambda: app_engine
    app.dependency_overrides[get_arq_pool] = _FakePool
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client:
        yield test_client
    app.dependency_overrides.clear()


async def _seed_user(engine: AsyncEngine) -> uuid.UUID:
    async with engine.begin() as conn:
        user_id: uuid.UUID = (
            await conn.execute(text("INSERT INTO users DEFAULT VALUES RETURNING id"))
        ).scalar_one()
        return user_id


async def _seed_consent(engine: AsyncEngine, user_id: uuid.UUID, policy_version: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO consents (user_id, purpose, policy_version) "
                "VALUES (:u, 'self_audit', :v)"
            ),
            {"u": user_id, "v": policy_version},
        )


async def _consent_rows(engine: AsyncEngine, user_id: uuid.UUID) -> list[tuple[Any, ...]]:
    """(purpose, special_category, policy_version, is_active) for the user, oldest first."""
    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT purpose, special_category, policy_version, revoked_at IS NULL "
                "FROM consents WHERE user_id = :u ORDER BY granted_at"
            ),
            {"u": user_id},
        )
        return [tuple(row) for row in result]


async def _audit_events(engine: AsyncEngine, user_id: uuid.UUID) -> list[tuple[str, Any]]:
    async with engine.connect() as conn:
        result = await conn.execute(
            text("SELECT action, detail FROM audit_log WHERE user_id = :u ORDER BY created_at"),
            {"u": user_id},
        )
        return [(row[0], row[1]) for row in result]


def _as(user_id: uuid.UUID) -> dict[str, str]:
    return {"X-Dev-User-Id": str(user_id)}


def _grant(purpose: str = "self_audit", policy_version: str = _VERSION) -> dict[str, str]:
    return {"purpose": purpose, "policy_version": policy_version}


# --------------------------------------------------------------- GET /v1/account --
async def test_new_account_has_no_consent_and_names_the_current_policy(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine)

    resp = await client.get("/v1/account", headers=_as(user))

    assert resp.status_code == 200
    assert resp.json() == {
        "consents": {
            "self_audit": _NOT_GRANTED,
            "art9_inference": _NOT_GRANTED,
            "decoy": _NOT_GRANTED,
        },
        "retention": "retain",
        "connected_accounts": [],
        "current_policy_version": "2026-10-12",
    }


async def test_account_lists_only_the_callers_connected_accounts_without_tokens(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user, other = await _seed_user(owner_engine), await _seed_user(owner_engine)
    async with owner_engine.begin() as conn:
        for owner, platform in ((user, "reddit"), (other, "x")):
            await conn.execute(
                text(
                    "INSERT INTO connected_accounts (user_id, platform, access_token_ct, status) "
                    "VALUES (:u, :p, :ct, 'active')"
                ),
                {"u": owner, "p": platform, "ct": b"\x00"},
            )

    accounts = (await client.get("/v1/account", headers=_as(user))).json()["connected_accounts"]

    assert [(a["platform"], a["status"]) for a in accounts] == [("reddit", "active")]
    assert set(accounts[0]) == {"id", "platform", "handle", "status"}


async def test_account_requires_authentication(client: AsyncClient) -> None:
    assert (await client.get("/v1/account")).status_code == 401
    assert (await client.post("/v1/account/consents", json=_grant())).status_code == 401
    assert (await client.delete("/v1/account/consents/self_audit")).status_code == 401


# ----------------------------------------------------------------- grant / revoke --
async def test_grant_returns_the_updated_account_and_audits_once(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine)

    resp = await client.post("/v1/account/consents", json=_grant(), headers=_as(user))

    assert resp.status_code == 200
    consents = resp.json()["consents"]
    assert consents["self_audit"]["granted"] is True
    assert consents["self_audit"]["policy_version"] == _VERSION
    assert consents["self_audit"]["granted_at"] is not None
    assert consents["art9_inference"] == _NOT_GRANTED  # each purpose is its own consent
    assert await _consent_rows(owner_engine, user) == [("self_audit", False, _VERSION, True)]
    assert await _audit_events(owner_engine, user) == [
        ("consent_granted", {"purpose": "self_audit", "policy_version": _VERSION})
    ]


async def test_art9_grant_is_recorded_as_special_category(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine)

    await client.post("/v1/account/consents", json=_grant("art9_inference"), headers=_as(user))

    assert await _consent_rows(owner_engine, user) == [("art9_inference", True, _VERSION, True)]


async def test_grant_then_run_is_accepted_and_revoke_then_run_is_refused(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine)
    before = await client.post("/v1/runs", json=_ATTACK, headers=_as(user))

    await client.post("/v1/account/consents", json=_grant(), headers=_as(user))
    granted = await client.post("/v1/runs", json=_ATTACK, headers=_as(user))
    revoked = await client.delete("/v1/account/consents/self_audit", headers=_as(user))
    after = await client.post("/v1/runs", json=_ATTACK, headers=_as(user))

    assert before.status_code == 403
    assert granted.status_code == 202
    assert revoked.status_code == 204
    assert after.status_code == 403
    assert after.json()["type"].endswith("/consent-missing")


async def test_revoke_keeps_the_record_and_audits_once(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine)
    await client.post("/v1/account/consents", json=_grant(), headers=_as(user))

    await client.delete("/v1/account/consents/self_audit", headers=_as(user))

    account = (await client.get("/v1/account", headers=_as(user))).json()
    assert account["consents"]["self_audit"] == _NOT_GRANTED
    assert await _consent_rows(owner_engine, user) == [("self_audit", False, _VERSION, False)]
    assert await _audit_events(owner_engine, user) == [
        ("consent_granted", {"purpose": "self_audit", "policy_version": _VERSION}),
        ("consent_revoked", {"purpose": "self_audit", "policy_version": _VERSION}),
    ]


async def test_repeating_a_grant_or_a_revoke_changes_nothing_and_audits_nothing(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine)

    await client.post("/v1/account/consents", json=_grant(), headers=_as(user))
    again = await client.post("/v1/account/consents", json=_grant(), headers=_as(user))
    assert again.status_code == 200
    assert len(await _audit_events(owner_engine, user)) == 1

    await client.delete("/v1/account/consents/self_audit", headers=_as(user))
    repeat = await client.delete("/v1/account/consents/self_audit", headers=_as(user))
    assert repeat.status_code == 204
    assert len(await _audit_events(owner_engine, user)) == 2


async def test_concurrent_grants_leave_one_active_consent_and_one_event(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine)

    responses = await asyncio.gather(
        *(client.post("/v1/account/consents", json=_grant(), headers=_as(user)) for _ in range(5))
    )

    assert [r.status_code for r in responses] == [200] * 5
    assert await _consent_rows(owner_engine, user) == [("self_audit", False, _VERSION, True)]
    assert len(await _audit_events(owner_engine, user)) == 1


async def test_grant_supersedes_a_consent_given_for_an_older_policy(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine)
    await _seed_consent(owner_engine, user, "2026-10-11")

    resp = await client.post("/v1/account/consents", json=_grant(), headers=_as(user))

    assert resp.json()["consents"]["self_audit"]["policy_version"] == _VERSION
    assert await _consent_rows(owner_engine, user) == [
        ("self_audit", False, "2026-10-11", False),  # kept as evidence, no longer active
        ("self_audit", False, _VERSION, True),
    ]
    assert len(await _audit_events(owner_engine, user)) == 1


@pytest.mark.parametrize("version", ["2026-10-11", "2026-10-13", "", " 2026-10-12", "\x00"])
async def test_grant_for_another_policy_version_is_409_and_writes_nothing(
    client: AsyncClient, owner_engine: AsyncEngine, version: str
) -> None:
    user = await _seed_user(owner_engine)

    resp = await client.post(
        "/v1/account/consents", json=_grant(policy_version=version), headers=_as(user)
    )

    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"].endswith("/consent-version-stale")
    assert await _consent_rows(owner_engine, user) == []
    assert await _audit_events(owner_engine, user) == []


async def test_unknown_purpose_is_422(client: AsyncClient, owner_engine: AsyncEngine) -> None:
    user = await _seed_user(owner_engine)

    grant = await client.post("/v1/account/consents", json=_grant("ads"), headers=_as(user))
    revoke = await client.delete("/v1/account/consents/ads", headers=_as(user))

    assert (grant.status_code, revoke.status_code) == (422, 422)


# ----------------------------------------------------------- durability + atomicity --
async def test_a_change_is_committed_before_the_response_is_sent(
    app_engine: AsyncEngine, owner_engine: AsyncEngine
) -> None:
    """Revocation is immediate only if the 204 means "committed", not "about to commit"."""
    user = await _seed_user(owner_engine)
    active_when_responding: list[bool] = []

    async def probe(scope: Scope, receive: Receive, send: Send) -> None:
        async def checked_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                rows = await _consent_rows(owner_engine, user)
                active_when_responding.append(any(row[3] for row in rows))
            await send(message)

        await app(scope, receive, checked_send)

    app.dependency_overrides[get_app_engine] = lambda: app_engine
    try:
        async with AsyncClient(
            transport=ASGITransport(app=probe), base_url="http://test"
        ) as probed:
            await probed.post("/v1/account/consents", json=_grant(), headers=_as(user))
            await probed.delete("/v1/account/consents/self_audit", headers=_as(user))
    finally:
        app.dependency_overrides.clear()

    assert active_when_responding == [True, False]


async def test_a_change_that_cannot_be_audited_is_not_made(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine)
    signature = "write_audit_event(text, jsonb)"
    async with owner_engine.begin() as conn:
        await conn.execute(text(f"REVOKE EXECUTE ON FUNCTION {signature} FROM glasshouse_app"))
    try:
        with pytest.raises(DBAPIError, match="permission denied for function write_audit_event"):
            await client.post("/v1/account/consents", json=_grant(), headers=_as(user))
    finally:
        async with owner_engine.begin() as conn:
            await conn.execute(text(f"GRANT EXECUTE ON FUNCTION {signature} TO glasshouse_app"))

    assert await _consent_rows(owner_engine, user) == []


# ---------------------------------------------------------------- tenant isolation --
async def test_user_cannot_see_or_change_another_users_consent_through_the_api(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user_a, user_b = await _seed_user(owner_engine), await _seed_user(owner_engine)
    await client.post("/v1/account/consents", json=_grant(), headers=_as(user_b))

    seen_by_a = (await client.get("/v1/account", headers=_as(user_a))).json()
    await client.delete("/v1/account/consents/self_audit", headers=_as(user_a))
    run_by_a = await client.post("/v1/runs", json=_ATTACK, headers=_as(user_a))

    assert seen_by_a["consents"]["self_audit"] == _NOT_GRANTED
    assert run_by_a.status_code == 403  # A can't borrow B's consent
    assert await _consent_rows(owner_engine, user_b) == [("self_audit", False, _VERSION, True)]
    assert await _audit_events(owner_engine, user_a) == []


async def test_rls_alone_blocks_cross_user_consent_access(
    app_engine: AsyncEngine, owner_engine: AsyncEngine
) -> None:
    """RLS layer: raw statements that name B's rows, with no app-layer check in the way."""
    user_a, user_b = await _seed_user(owner_engine), await _seed_user(owner_engine)
    await _seed_consent(owner_engine, user_b, _VERSION)

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_a)
        for statement in (
            "SELECT id FROM consents WHERE user_id = :b",
            "UPDATE consents SET revoked_at = now() WHERE user_id = :b RETURNING id",
            "DELETE FROM consents WHERE user_id = :b RETURNING id",
        ):
            assert (await conn.execute(text(statement), {"b": user_b})).all() == []
        with pytest.raises(DBAPIError, match="row-level security"):
            await conn.execute(
                text(
                    "INSERT INTO consents (user_id, purpose, policy_version) "
                    "VALUES (:b, 'decoy', 'v')"
                ),
                {"b": user_b},
            )

    assert await _consent_rows(owner_engine, user_b) == [("self_audit", False, _VERSION, True)]


async def test_app_check_alone_blocks_cross_user_consent_access(owner_engine: AsyncEngine) -> None:
    """App layer: the same repository calls on the owner engine, which bypasses RLS entirely."""
    user_a, user_b = await _seed_user(owner_engine), await _seed_user(owner_engine)
    await _seed_consent(owner_engine, user_b, "2026-10-11")

    async with owner_engine.begin() as conn:
        assert await consents_repo.list_active_consents(conn, user_a) == []
        assert await consents_repo.revoke_active_consent(conn, user_a, "self_audit") is None
        await consents_repo.activate_consent(
            conn, user_a, "self_audit", policy_version=_VERSION, special_category=False
        )

    # A's grant superseded nothing of B's, although B's row is for an older version.
    assert await _consent_rows(owner_engine, user_b) == [("self_audit", False, "2026-10-11", True)]
