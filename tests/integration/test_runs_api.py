"""M1.9 — POST /v1/runs creates a queued run and enqueues the attack (async lifecycle).

Real Alembic schema (consents + the v2 run tables), app-role + RLS. The arq pool is faked (no
Redis) and records the enqueue; the worker's execution is covered by test_attack_joint. Asserts the
consent gate (fail closed), idempotency, status, and RLS isolation.
"""

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.api.deps import get_app_engine, get_arq_pool
from app.api.errors import NotFound
from app.api.v1.runs import cancel_run
from app.core.config import get_consent_settings, get_database_settings
from app.db.rls import set_rls_context
from app.gateway.prompts import ADVERSARY_VERSION, ENGINE_VERSION
from app.main import app
from app.repositories.profiles import get_or_create_self_profile
from app.repositories.runs import insert_run_v2

_POLICY_VERSION = get_consent_settings().current_policy_version


class _FakePool:
    """Records enqueue_job calls (no Redis); the endpoint ignores the returned Job."""

    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...], str | None]] = []

    async def enqueue_job(
        self, function: str, *args: Any, _job_id: str | None = None, **kwargs: Any
    ) -> object:
        self.jobs.append((function, args, _job_id))
        return object()


@pytest.fixture(scope="module")
def runs_container() -> Iterator[PostgresContainer]:
    with PostgresContainer(
        image="pgvector/pgvector:pg16",
        username="glasshouse",
        password="glasshouse",
        dbname="glasshouse",
        driver="psycopg",
    ) as container:
        os.environ["DATABASE_URL"] = container.get_connection_url(driver="asyncpg")
        get_database_settings.cache_clear()
        try:
            command.upgrade(Config("alembic.ini"), "head")
        finally:
            get_database_settings.cache_clear()
        yield container


@pytest_asyncio.fixture
async def owner_engine(runs_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(runs_container.get_connection_url(driver="asyncpg"))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def app_engine(runs_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    host = runs_container.get_container_host_ip()
    port = runs_container.get_exposed_port(5432)
    url = f"postgresql+asyncpg://glasshouse_app:glasshouse_app@{host}:{port}/glasshouse"
    engine = create_async_engine(url)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def pool() -> _FakePool:
    return _FakePool()


@pytest_asyncio.fixture
async def client(app_engine: AsyncEngine, pool: _FakePool) -> AsyncIterator[AsyncClient]:
    app.dependency_overrides[get_app_engine] = lambda: app_engine
    app.dependency_overrides[get_arq_pool] = lambda: pool
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as test_client:
        yield test_client
    app.dependency_overrides.clear()


async def _seed_user(
    engine: AsyncEngine, *, consented: bool, policy_version: str = _POLICY_VERSION
) -> uuid.UUID:
    async with engine.begin() as conn:
        user_id: uuid.UUID = (
            await conn.execute(text("INSERT INTO users DEFAULT VALUES RETURNING id"))
        ).scalar_one()
        if consented:
            await conn.execute(
                text(
                    "INSERT INTO consents (user_id, purpose, policy_version) "
                    "VALUES (:u, 'self_audit', :v)"
                ),
                {"u": user_id, "v": policy_version},
            )
    return user_id


_ATTACK = {"type": "attack", "params": {}}


async def _seed_inference_for(
    app_engine: AsyncEngine, user_id: uuid.UUID, attribute: str = "location"
) -> uuid.UUID:
    """Persist a minimal inference for `user_id`; returns its id (a remediation target)."""
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        profile_id = await get_or_create_self_profile(conn, user_id)
        run_id = await insert_run_v2(
            conn, profile_id, run_type="attack", status="succeeded", engine_version=ENGINE_VERSION
        )
        inference_id: uuid.UUID = (
            await conn.execute(
                text(
                    "INSERT INTO inferences (run_id, profile_id, attribute_code, modality, status, "
                    "engine_version, reasoning_reveals_art9) "
                    "VALUES (:r, :p, :a, 'text', 'inferred', :ev, false) RETURNING id"
                ),
                {"r": run_id, "p": profile_id, "a": attribute, "ev": ENGINE_VERSION},
            )
        ).scalar_one()
        return inference_id


async def test_remediation_enqueue_scopes_to_target_and_enqueues(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine, pool: _FakePool
) -> None:
    user = await _seed_user(owner_engine, consented=True)
    inference_id = await _seed_inference_for(app_engine, user)
    body = {"type": "remediation", "params": {"inference_id": str(inference_id)}}

    resp = await client.post("/v1/runs", json=body, headers={"X-Dev-User-Id": str(user)})

    assert resp.status_code == 202
    run_id = resp.json()["run_id"]
    assert pool.jobs == [
        ("remediation_run", (run_id, str(user), str(inference_id), False), f"remediation:{run_id}")
    ]
    async with owner_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT type, engine_version FROM runs WHERE id = :r"), {"r": run_id}
            )
        ).one()
    assert row[0] == "remediation" and row[1] == ADVERSARY_VERSION  # proof pins adversary engine


async def test_remediation_foreign_inference_is_404(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine, pool: _FakePool
) -> None:
    user_a = await _seed_user(owner_engine, consented=True)
    user_b = await _seed_user(owner_engine, consented=True)
    inference_id = await _seed_inference_for(app_engine, user_a)  # A's inference
    body = {"type": "remediation", "params": {"inference_id": str(inference_id)}}

    resp = await client.post("/v1/runs", json=body, headers={"X-Dev-User-Id": str(user_b)})

    assert resp.status_code == 404  # B can't target A's inference — RLS-hidden, no IDOR signal
    assert pool.jobs == []  # nothing enqueued


async def test_remediation_missing_inference_id_is_422(
    client: AsyncClient, owner_engine: AsyncEngine, pool: _FakePool
) -> None:
    user = await _seed_user(owner_engine, consented=True)
    body = {"type": "remediation", "params": {}}  # no inference_id

    resp = await client.post("/v1/runs", json=body, headers={"X-Dev-User-Id": str(user)})

    assert resp.status_code == 422  # the params fail validation at the boundary
    assert pool.jobs == []


async def test_remediation_decoy_without_consent_is_forbidden(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine, pool: _FakePool
) -> None:
    # the decoy option publishes a falsehood — requesting it without standing decoy consent → 403.
    user = await _seed_user(owner_engine, consented=True)  # self_audit only, no decoy consent
    inference_id = await _seed_inference_for(app_engine, user)
    body = {"type": "remediation", "params": {"inference_id": str(inference_id), "decoy": True}}

    resp = await client.post("/v1/runs", json=body, headers={"X-Dev-User-Id": str(user)})

    assert resp.status_code == 403  # fail closed on the deception gate
    assert pool.jobs == []  # nothing enqueued


async def test_post_creates_queued_run_and_enqueues(
    client: AsyncClient, owner_engine: AsyncEngine, pool: _FakePool
) -> None:
    user = await _seed_user(owner_engine, consented=True)
    resp = await client.post("/v1/runs", json=_ATTACK, headers={"X-Dev-User-Id": str(user)})

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "queued"
    run_id = body["run_id"]
    # the run row exists, queued; the worker job was enqueued with the run + user ids.
    async with owner_engine.connect() as conn:
        status_value = (
            await conn.execute(text("SELECT status FROM runs WHERE id = :r"), {"r": run_id})
        ).scalar_one()
    assert status_value == "queued"
    assert pool.jobs == [("attack_run", (run_id, str(user)), f"attack:{run_id}")]


async def test_post_without_consent_is_forbidden(
    client: AsyncClient, owner_engine: AsyncEngine, pool: _FakePool
) -> None:
    user = await _seed_user(owner_engine, consented=False)
    resp = await client.post("/v1/runs", json=_ATTACK, headers={"X-Dev-User-Id": str(user)})

    assert resp.status_code == 403
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"].endswith("/consent-missing")
    assert pool.jobs == []  # nothing enqueued — fail closed before the queue


async def test_outdated_consent_blocks_a_new_run_but_not_reading_or_export(
    client: AsyncClient, owner_engine: AsyncEngine, pool: _FakePool
) -> None:
    user = await _seed_user(owner_engine, consented=True, policy_version="an-earlier-text")
    headers = {"X-Dev-User-Id": str(user)}

    refused = await client.post("/v1/runs", json=_ATTACK, headers=headers)

    assert refused.status_code == 403
    assert refused.json()["type"].endswith("/consent-outdated")  # not "consent-missing"
    assert pool.jobs == []
    assert (await client.get("/v1/runs", headers=headers)).status_code == 200
    assert (await client.get("/v1/inferences", headers=headers)).status_code == 200
    assert (await client.post("/v1/account/export", headers=headers)).status_code == 202


async def test_outdated_art9_consent_blocks_a_special_category_remediation(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine, pool: _FakePool
) -> None:
    user = await _seed_user(owner_engine, consented=True)  # self_audit is current
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO consents (user_id, purpose, special_category, policy_version) "
                "VALUES (:u, 'art9_inference', true, 'an-earlier-text')"
            ),
            {"u": user},
        )
    inference_id = await _seed_inference_for(app_engine, user, "birthplace")
    body = {"type": "remediation", "params": {"inference_id": str(inference_id)}}

    resp = await client.post("/v1/runs", json=body, headers={"X-Dev-User-Id": str(user)})

    assert resp.status_code == 403
    assert resp.json()["type"].endswith("/consent-outdated")
    assert pool.jobs == []


async def test_the_run_is_committed_before_its_job_is_queued(
    client: AsyncClient,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    pool: _FakePool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker that takes the job at once would otherwise find no run and drop it for good."""
    user = await _seed_user(owner_engine, consented=True)
    inference_id = await _seed_inference_for(app_engine, user)
    found: list[str | None] = []

    async def look_up_the_run(function: str, run_id: str, *args: Any, **kwargs: Any) -> object:
        async with owner_engine.connect() as conn:
            row = await conn.execute(text("SELECT status FROM runs WHERE id = :r"), {"r": run_id})
            found.append(row.scalar_one_or_none())
        return object()

    monkeypatch.setattr(pool, "enqueue_job", look_up_the_run)

    for body in (
        _ATTACK,
        {"type": "remediation", "params": {"inference_id": str(inference_id)}},
    ):
        await client.post("/v1/runs", json=body, headers={"X-Dev-User-Id": str(user)})

    assert found == ["queued", "queued"]


async def test_an_unreachable_queue_leaves_no_run_so_a_retry_works(
    client: AsyncClient, owner_engine: AsyncEngine, pool: _FakePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(owner_engine, consented=True)
    headers = {"X-Dev-User-Id": str(user), "Idempotency-Key": "queue-down"}

    async def refuse(*args: Any, **kwargs: Any) -> object:
        raise RedisConnectionError("connection refused")

    with monkeypatch.context() as patched:
        patched.setattr(pool, "enqueue_job", refuse)
        refused = await client.post("/v1/runs", json=_ATTACK, headers=headers)
    async with owner_engine.connect() as conn:
        left = await conn.execute(
            text("SELECT count(*) FROM runs WHERE idempotency_key = 'queue-down'")
        )
        assert left.scalar_one() == 0
    retried = await client.post("/v1/runs", json=_ATTACK, headers=headers)

    assert (refused.status_code, retried.status_code) == (503, 202)
    assert len(pool.jobs) == 1


async def test_idempotency_key_dedupes(
    client: AsyncClient, owner_engine: AsyncEngine, pool: _FakePool
) -> None:
    user = await _seed_user(owner_engine, consented=True)
    headers = {"X-Dev-User-Id": str(user), "Idempotency-Key": "retry-1"}

    first = await client.post("/v1/runs", json=_ATTACK, headers=headers)
    second = await client.post("/v1/runs", json=_ATTACK, headers=headers)

    assert first.json()["run_id"] == second.json()["run_id"]
    async with owner_engine.connect() as conn:
        count = (
            await conn.execute(text("SELECT count(*) FROM runs WHERE idempotency_key = 'retry-1'"))
        ).scalar_one()
    assert count == 1 and len(pool.jobs) == 1  # one run, one enqueue


async def test_two_users_can_send_the_same_idempotency_key(
    client: AsyncClient, owner_engine: AsyncEngine, pool: _FakePool
) -> None:
    user_a = await _seed_user(owner_engine, consented=True)
    user_b = await _seed_user(owner_engine, consented=True)
    key = {"Idempotency-Key": "same-key"}

    first = await client.post(
        "/v1/runs", json=_ATTACK, headers={"X-Dev-User-Id": str(user_a), **key}
    )
    second = await client.post(
        "/v1/runs", json=_ATTACK, headers={"X-Dev-User-Id": str(user_b), **key}
    )
    replay = await client.post(
        "/v1/runs", json=_ATTACK, headers={"X-Dev-User-Id": str(user_b), **key}
    )

    assert (first.status_code, second.status_code) == (202, 202)
    assert first.json()["run_id"] != second.json()["run_id"]
    assert replay.json()["run_id"] == second.json()["run_id"]  # a retry still finds its own run
    assert len(pool.jobs) == 2


async def test_get_returns_status(client: AsyncClient, owner_engine: AsyncEngine) -> None:
    user = await _seed_user(owner_engine, consented=True)
    headers = {"X-Dev-User-Id": str(user)}
    run_id = (await client.post("/v1/runs", json=_ATTACK, headers=headers)).json()["run_id"]

    fetched = await client.get(f"/v1/runs/{run_id}", headers=headers)

    assert fetched.status_code == 200
    assert fetched.json()["status"] == "queued" and fetched.json()["type"] == "attack"


async def test_run_invisible_to_other_user(client: AsyncClient, owner_engine: AsyncEngine) -> None:
    user_a = await _seed_user(owner_engine, consented=True)
    user_b = await _seed_user(owner_engine, consented=True)
    run_id = (
        await client.post("/v1/runs", json=_ATTACK, headers={"X-Dev-User-Id": str(user_a)})
    ).json()["run_id"]

    other = await client.get(f"/v1/runs/{run_id}", headers={"X-Dev-User-Id": str(user_b)})

    assert other.status_code == 404  # RLS-hidden → 404, no IDOR signal


async def test_missing_user_is_unauthorized(client: AsyncClient) -> None:
    resp = await client.post("/v1/runs", json=_ATTACK)
    assert resp.status_code == 401


async def test_run_events_streams_status(client: AsyncClient, owner_engine: AsyncEngine) -> None:
    user = await _seed_user(owner_engine, consented=True)
    headers = {"X-Dev-User-Id": str(user)}
    run_id = (await client.post("/v1/runs", json=_ATTACK, headers=headers)).json()["run_id"]
    async with owner_engine.begin() as conn:  # terminal so the SSE stream emits + closes at once
        await conn.execute(
            text("UPDATE runs SET status = 'succeeded', finished_at = now() WHERE id = :r"),
            {"r": run_id},
        )

    resp = await client.get(f"/v1/runs/{run_id}/events", headers=headers)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert "event: status" in resp.text and "event: done" in resp.text and "succeeded" in resp.text


async def test_run_events_404_for_unknown_run(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine, consented=True)
    resp = await client.get(f"/v1/runs/{uuid.uuid4()}/events", headers={"X-Dev-User-Id": str(user)})
    assert resp.status_code == 404


async def test_cancel_run_handler(owner_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    """Invoke the handler directly (not via ASGI): cancels a queued run; unknown → NotFound."""
    user = await _seed_user(owner_engine, consented=True)
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user)
        profile_id = await get_or_create_self_profile(conn, user)
        run_id = await insert_run_v2(
            conn, profile_id, run_type="attack", status="queued", engine_version=ENGINE_VERSION
        )
        result = await cancel_run(run_id, conn)
        assert result.status == "canceled"

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user)
        with pytest.raises(NotFound):
            await cancel_run(uuid.uuid4(), conn)


async def test_cancel_marks_queued_run_canceled(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine, consented=True)
    headers = {"X-Dev-User-Id": str(user)}
    run_id = (await client.post("/v1/runs", json=_ATTACK, headers=headers)).json()["run_id"]

    resp = await client.post(f"/v1/runs/{run_id}:cancel", headers=headers)

    assert resp.status_code == 202 and resp.json()["status"] == "canceled"
    async with owner_engine.connect() as conn:
        status_value = (
            await conn.execute(text("SELECT status FROM runs WHERE id = :r"), {"r": run_id})
        ).scalar_one()
    assert status_value == "canceled"


async def test_cancel_unknown_run_is_404(client: AsyncClient, owner_engine: AsyncEngine) -> None:
    user = await _seed_user(owner_engine, consented=True)
    resp = await client.post(
        f"/v1/runs/{uuid.uuid4()}:cancel", headers={"X-Dev-User-Id": str(user)}
    )
    assert resp.status_code == 404


async def test_cancel_terminal_run_is_unchanged(
    client: AsyncClient, owner_engine: AsyncEngine
) -> None:
    """Cancelling a run that already finished must return its terminal status, not overwrite it."""
    user = await _seed_user(owner_engine, consented=True)
    headers = {"X-Dev-User-Id": str(user)}
    run_id = (await client.post("/v1/runs", json=_ATTACK, headers=headers)).json()["run_id"]
    async with owner_engine.begin() as conn:  # simulate the worker having finished the run
        await conn.execute(
            text("UPDATE runs SET status = 'succeeded', finished_at = now() WHERE id = :r"),
            {"r": run_id},
        )

    resp = await client.post(f"/v1/runs/{run_id}:cancel", headers=headers)

    assert resp.status_code == 202 and resp.json()["status"] == "succeeded"  # guard: not clobbered
