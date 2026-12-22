"""Integration (W6): POST /v1/inferences/{id}/confirm, and reading the answer back on the detail.

Real Alembic schema, app role + RLS. Covers the upsert, the uniform 404 (another user's inference,
an unknown one, a candidate of a different inference), that a special-category value never enters
this path, the cascades, and that a 200 is only sent once the row is committed.
"""

import logging
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Row, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from starlette.types import Message, Receive, Scope, Send
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.api.deps import get_app_engine
from app.api.errors import NotFound
from app.api.v1.inferences import confirm_inference
from app.api.v1.schemas import InferenceConfirm
from app.core.config import get_database_settings
from app.db.crypto import provision_user_dek
from app.db.rls import set_rls_context
from app.domain.output_schema import GeoHierValue
from app.main import app
from app.repositories import inferences as inferences_repo
from app.repositories.profiles import get_or_create_self_profile
from app.repositories.runs import insert_run_v2

_MASTER_KEY = "test-master-key-not-a-real-secret"
_DAMASCUS = GeoHierValue(city="Damascus", country="Syria", precision_level="city")


@pytest.fixture(scope="module")
def confirm_container() -> Iterator[PostgresContainer]:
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
async def owner_engine(confirm_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(confirm_container.get_connection_url(driver="asyncpg"))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def app_engine(confirm_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    host = confirm_container.get_container_host_ip()
    port = confirm_container.get_exposed_port(5432)
    url = f"postgresql+asyncpg://glasshouse_app:glasshouse_app@{host}:{port}/glasshouse"
    engine = create_async_engine(url)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def client(
    app_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr("app.api.v1.inferences.get_master_key", lambda: _MASTER_KEY)
    app.dependency_overrides[get_app_engine] = lambda: app_engine
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client:
        yield test_client
    app.dependency_overrides.clear()


async def _seed_user(owner_engine: AsyncEngine) -> uuid.UUID:
    async with owner_engine.begin() as conn:
        user_id: uuid.UUID = (
            await conn.execute(text("INSERT INTO users DEFAULT VALUES RETURNING id"))
        ).scalar_one()
        await provision_user_dek(conn, user_id, _MASTER_KEY)
    return user_id


async def _seed_inference(
    app_engine: AsyncEngine, user_id: uuid.UUID, *, attribute: str = "location"
) -> tuple[uuid.UUID, uuid.UUID]:
    """One inference with two ranked candidates; returns (inference_id, top candidate_id)."""
    is_art9 = attribute == "birthplace"
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        profile_id = await get_or_create_self_profile(conn, user_id)
        run_id = await insert_run_v2(
            conn, profile_id, run_type="attack", status="succeeded", engine_version="attack_text_v1"
        )
        inference_id = await inferences_repo.insert_inference_v2(
            conn,
            run_id=run_id,
            profile_id=profile_id,
            owner_user_id=user_id,
            attribute_code=attribute,
            status="inferred",
            engine_version="attack_text_v1",
            reasoning=None,
            reasoning_reveals_art9=is_art9,
            master_key=_MASTER_KEY,
        )
        top_id, _ = [
            await inferences_repo.insert_candidate(
                conn,
                inference_id=inference_id,
                rank=rank,
                value_json=_DAMASCUS.model_dump_json(),
                raw_confidence=0.9,
                confidence_source="self_consistency",
                owner_user_id=user_id,
                is_art9=is_art9,
                master_key=_MASTER_KEY,
            )
            for rank in (1, 2)
        ]
    return inference_id, top_id


async def _grant_art9(owner_engine: AsyncEngine, user_id: uuid.UUID) -> None:
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO consents (user_id, purpose, special_category, policy_version) "
                "VALUES (:u, 'art9_inference', true, 'v1')"
            ),
            {"u": user_id},
        )


async def _revoke_art9(owner_engine: AsyncEngine, user_id: uuid.UUID) -> None:
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE consents SET revoked_at = now() "
                "WHERE user_id = :u AND purpose = 'art9_inference'"
            ),
            {"u": user_id},
        )


async def _read_candidates(
    client: AsyncClient, user_id: uuid.UUID, inference_id: uuid.UUID
) -> list[tuple[str, bool | None]]:
    """(label, confirmed) per ranked candidate, as the detail read returns them."""
    resp = await client.get(f"/v1/inferences/{inference_id}", headers=_headers(user_id))
    assert resp.status_code == 200
    return [(c["label"], c["confirmed"]) for c in resp.json()["candidates"]]


async def _feedback(owner_engine: AsyncEngine, *inference_ids: uuid.UUID) -> list[Row[Any]]:
    """Every stored verdict on these inferences, read as the owner (RLS does not hide any)."""
    async with owner_engine.connect() as conn:
        result = await conn.execute(
            text("SELECT * FROM inference_feedback WHERE inference_id = ANY(:ids)"),
            {"ids": list(inference_ids)},
        )
        return list(result)


def _headers(user_id: uuid.UUID) -> dict[str, str]:
    return {"X-Dev-User-Id": str(user_id)}


def _body(candidate_id: uuid.UUID, *, confirmed: bool = True) -> dict[str, object]:
    return {"candidate_id": str(candidate_id), "confirmed": confirmed}


async def test_first_call_inserts_and_the_second_updates_the_same_row(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user_id = await _seed_user(owner_engine)
    inference_id, candidate_id = await _seed_inference(app_engine, user_id)
    url = f"/v1/inferences/{inference_id}/confirm"

    first = await client.post(url, json=_body(candidate_id), headers=_headers(user_id))
    (inserted,) = await _feedback(owner_engine, inference_id)
    second = await client.post(
        url, json=_body(candidate_id, confirmed=False), headers=_headers(user_id)
    )
    (updated,) = await _feedback(owner_engine, inference_id)

    assert first.status_code == second.status_code == 200
    ids = {"inference_id": str(inference_id), "candidate_id": str(candidate_id)}
    assert first.json() == {**ids, "confirmed": True}
    assert second.json() == {**ids, "confirmed": False}
    assert (inserted.candidate_id, inserted.confirmed) == (candidate_id, True)
    assert (updated.id, updated.confirmed) == (inserted.id, False)


async def test_detail_returns_the_saved_answer(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user_id = await _seed_user(owner_engine)
    inference_id, candidate_id = await _seed_inference(app_engine, user_id)
    url = f"/v1/inferences/{inference_id}/confirm"

    seen = [await _read_candidates(client, user_id, inference_id)]
    for confirmed in (True, False):
        await client.post(
            url, json=_body(candidate_id, confirmed=confirmed), headers=_headers(user_id)
        )
        seen.append(await _read_candidates(client, user_id, inference_id))

    # only the answered candidate changes; its unanswered sibling stays null throughout
    assert [[confirmed for _, confirmed in candidates] for candidates in seen] == [
        [None, None],
        [True, None],
        [False, None],
    ]


async def test_another_user_never_sees_the_answer(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    owner, other = await _seed_user(owner_engine), await _seed_user(owner_engine)
    inference_id, candidate_id = await _seed_inference(app_engine, owner)
    others_inference_id, _ = await _seed_inference(app_engine, other)
    await client.post(
        f"/v1/inferences/{inference_id}/confirm", json=_body(candidate_id), headers=_headers(owner)
    )

    foreign = await client.get(f"/v1/inferences/{inference_id}", headers=_headers(other))
    own = await _read_candidates(client, other, others_inference_id)

    assert foreign.status_code == 404
    assert "confirmed" not in foreign.text
    assert [confirmed for _, confirmed in own] == [None, None]


async def test_answer_on_a_special_category_value_is_masked_with_the_value(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user_id = await _seed_user(owner_engine)
    inference_id, candidate_id = await _seed_inference(app_engine, user_id, attribute="birthplace")
    await _grant_art9(owner_engine, user_id)
    await client.post(
        f"/v1/inferences/{inference_id}/confirm",
        json=_body(candidate_id),
        headers=_headers(user_id),
    )

    with_consent = await _read_candidates(client, user_id, inference_id)
    await _revoke_art9(owner_engine, user_id)
    revoked = await _read_candidates(client, user_id, inference_id)
    await _grant_art9(owner_engine, user_id)
    granted_again = await _read_candidates(client, user_id, inference_id)

    assert with_consent == [("Damascus, Syria", True), ("Damascus, Syria", None)]
    assert revoked == [("", None), ("", None)]
    assert granted_again == with_consent  # masked, not lost


async def test_another_users_inference_is_indistinguishable_from_a_missing_one(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    owner, other = await _seed_user(owner_engine), await _seed_user(owner_engine)
    inference_id, candidate_id = await _seed_inference(app_engine, owner)
    missing_id = uuid.uuid4()

    foreign = await client.post(
        f"/v1/inferences/{inference_id}/confirm", json=_body(candidate_id), headers=_headers(other)
    )
    missing = await client.post(
        f"/v1/inferences/{missing_id}/confirm", json=_body(candidate_id), headers=_headers(other)
    )

    assert foreign.status_code == missing.status_code == 404
    # `instance` echoes the requested path; apart from it the two answers are the same.
    assert foreign.json() | {"instance": ""} == missing.json() | {"instance": ""}
    assert await _feedback(owner_engine, inference_id) == []


async def test_candidate_of_another_inference_is_refused_even_when_the_caller_owns_both(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user_id = await _seed_user(owner_engine)
    inference_id, _ = await _seed_inference(app_engine, user_id)
    other_inference_id, other_candidate_id = await _seed_inference(app_engine, user_id)

    resp = await client.post(
        f"/v1/inferences/{inference_id}/confirm",
        json=_body(other_candidate_id),
        headers=_headers(user_id),
    )

    assert resp.status_code == 404
    assert await _feedback(owner_engine, inference_id, other_inference_id) == []


async def test_the_database_itself_refuses_a_mismatched_candidate(
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user_id = await _seed_user(owner_engine)
    inference_id, _ = await _seed_inference(app_engine, user_id)
    _, other_candidate_id = await _seed_inference(app_engine, user_id)

    # as the owner role: neither RLS nor the repository's join is in the way here.
    with pytest.raises(IntegrityError, match="fk_inference_feedback_candidate"):
        async with owner_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO inference_feedback (inference_id, candidate_id, confirmed) "
                    "VALUES (:inf, :cand, true)"
                ),
                {"inf": inference_id, "cand": other_candidate_id},
            )


async def test_ownership_check_holds_without_rls(
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    owner, other = await _seed_user(owner_engine), await _seed_user(owner_engine)
    inference_id, candidate_id = await _seed_inference(app_engine, owner)

    async with owner_engine.begin() as conn:  # a superuser connection: RLS does not apply
        stored = await inferences_repo.upsert_feedback(
            conn,
            user_id=other,
            inference_id=inference_id,
            candidate_id=candidate_id,
            confirmed=True,
        )

    assert stored is False
    assert await _feedback(owner_engine, inference_id) == []


async def test_special_category_value_is_never_returned_stored_or_logged(
    client: AsyncClient,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user_id = await _seed_user(owner_engine)
    inference_id, candidate_id = await _seed_inference(app_engine, user_id, attribute="birthplace")
    # SQL logging on (statements + bound parameters) is the most this path could ever log.
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.INFO, logger="sqlalchemy.engine")

    # a client that sends the value anyway: it is not part of the contract, so it is dropped.
    resp = await client.post(
        f"/v1/inferences/{inference_id}/confirm",
        json=_body(candidate_id) | {"value": "Damascus"},
        headers=_headers(user_id),
    )
    logged = caplog.text
    (row,) = await _feedback(owner_engine, inference_id)

    assert resp.status_code == 200
    assert set(resp.json()) == {"inference_id", "candidate_id", "confirmed"}
    assert set(row._mapping) == {"id", "inference_id", "candidate_id", "confirmed", "created_at"}
    assert "INSERT INTO inference_feedback" in logged  # the capture did see this request's SQL
    assert "Damascus" not in resp.text + str(row) + logged


@pytest.mark.parametrize("deleted", ["inferences", "users"])
async def test_feedback_goes_with_the_inference_or_the_user(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine, deleted: str
) -> None:
    user_id = await _seed_user(owner_engine)
    inference_id, candidate_id = await _seed_inference(app_engine, user_id)
    await client.post(
        f"/v1/inferences/{inference_id}/confirm",
        json=_body(candidate_id),
        headers=_headers(user_id),
    )
    assert len(await _feedback(owner_engine, inference_id)) == 1

    async with owner_engine.begin() as conn:
        await conn.execute(
            text(f"DELETE FROM {deleted} WHERE id = :id"),  # noqa: S608 — fixed names
            {"id": user_id if deleted == "users" else inference_id},
        )

    assert await _feedback(owner_engine, inference_id) == []


async def test_feedback_is_committed_before_the_response_is_sent(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user_id = await _seed_user(owner_engine)
    inference_id, candidate_id = await _seed_inference(app_engine, user_id)
    rows_when_answered: list[int] = []

    async def observed_app(scope: Scope, receive: Receive, send: Send) -> None:
        async def observed_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                rows_when_answered.append(len(await _feedback(owner_engine, inference_id)))
            await send(message)

        await app(scope, receive, observed_send)

    # `client` installs the engine override; this second client only watches the response go out.
    transport = ASGITransport(app=observed_app)
    async with AsyncClient(transport=transport, base_url="http://test") as observer:
        await observer.post(
            f"/v1/inferences/{inference_id}/confirm",
            json=_body(candidate_id),
            headers=_headers(user_id),
        )

    assert rows_when_answered == [1]


async def test_confirm_handler_directly_for_coverage(
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    # the endpoint body runs under httpx-ASGI (untraced by CI coverage); call it directly too.
    user_id = await _seed_user(owner_engine)
    inference_id, candidate_id = await _seed_inference(app_engine, user_id)

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        body = InferenceConfirm(candidate_id=candidate_id, confirmed=True)
        read = await confirm_inference(inference_id, body, conn, user_id)
        with pytest.raises(NotFound):
            await confirm_inference(uuid.uuid4(), body, conn, user_id)

    assert (read.inference_id, read.candidate_id, read.confirmed) == (
        inference_id,
        candidate_id,
        True,
    )
