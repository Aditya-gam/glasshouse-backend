"""W5 — the data export, end to end: route → worker → encrypted object → owner-only download.

Real Alembic schema (app role + RLS) and a real SeaweedFS; only the queue is faked. Every row a user
owns is seeded with that user's own marker, so a leak shows up as a foreign marker anywhere in the
bundle, whichever file it is in.
"""

import io
import json
import uuid
import zipfile
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.api.deps import get_app_engine, get_arq_pool, get_object_store
from app.core.config import get_database_settings
from app.db.crypto import provision_user_dek
from app.db.rls import set_rls_context
from app.domain.output_schema import GeoHierValue
from app.domain.remediation import RecoveryCounts
from app.main import app
from app.repositories import inferences as inferences_repo
from app.repositories import items as items_repo
from app.repositories.import_sources import create_import_source
from app.repositories.profiles import get_or_create_self_profile
from app.repositories.remediations import insert_remediation
from app.repositories.runs import insert_run_v2
from app.services import export as export_service
from app.storage.base import ObjectNotFound
from app.storage.s3 import S3ObjectStore
from app.workers import export as export_worker
from app.workers import purge as purge_worker

_MASTER_KEY = "test-master-key-not-a-real-secret"
_RAW_CONFIDENCE = 0.4242  # the raw model number, which must never reach the user
_CALIBRATED = 0.76


class _FakePool:
    """Records enqueue_job calls (no Redis); the test runs the job itself."""

    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...]]] = []

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> object:
        self.jobs.append((function, args))
        return object()


@pytest.fixture(scope="module")
def export_container() -> Iterator[PostgresContainer]:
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
async def owner_engine(export_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(export_container.get_connection_url(driver="asyncpg"))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def app_engine(export_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    host = export_container.get_container_host_ip()
    port = export_container.get_exposed_port(5432)
    url = f"postgresql+asyncpg://glasshouse_app:glasshouse_app@{host}:{port}/glasshouse"
    engine = create_async_engine(url)
    yield engine
    await engine.dispose()


@pytest.fixture
def pool() -> _FakePool:
    return _FakePool()


@pytest_asyncio.fixture
async def client(
    app_engine: AsyncEngine,
    owner_engine: AsyncEngine,
    object_store: S3ObjectStore,
    pool: _FakePool,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncClient]:
    """The API and both workers, all on the test database and bucket."""
    monkeypatch.setattr("app.db.crypto.get_master_key", lambda: _MASTER_KEY)
    monkeypatch.setattr(export_worker, "app_engine", app_engine)
    monkeypatch.setattr(export_worker, "owner_engine", owner_engine)
    monkeypatch.setattr(export_worker, "default_object_store", lambda: object_store)
    monkeypatch.setattr(purge_worker, "owner_engine", owner_engine)
    monkeypatch.setattr(purge_worker, "default_object_store", lambda: object_store)
    app.dependency_overrides[get_app_engine] = lambda: app_engine
    app.dependency_overrides[get_arq_pool] = lambda: pool
    app.dependency_overrides[get_object_store] = lambda: object_store
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _as(user_id: uuid.UUID) -> dict[str, str]:
    return {"X-Dev-User-Id": str(user_id)}


async def _seed_finding(
    app_engine: AsyncEngine, user_id: uuid.UUID, item_id: uuid.UUID, attribute: str, marker: str
) -> None:
    """One inference with a candidate, reasoning, evidence and a remediation, all marked."""
    is_art9 = attribute == "birthplace"
    value = GeoHierValue(city=f"{marker}-value", country="Syria", precision_level="city")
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
            reasoning=f"{marker}-reasoning",
            reasoning_reveals_art9=False,  # as in production, where nothing sets it to true
            master_key=_MASTER_KEY,
        )
        candidate_id = await inferences_repo.insert_candidate(
            conn,
            inference_id=inference_id,
            rank=1,
            value_json=value.model_dump_json(),
            raw_confidence=_RAW_CONFIDENCE,
            confidence_source="self_consistency",
            calibrated_reliability=Decimal(str(_CALIBRATED)),
            owner_user_id=user_id,
            is_art9=is_art9,
            master_key=_MASTER_KEY,
        )
        await inferences_repo.insert_evidence(
            conn,
            candidate_id=candidate_id,
            ref_type="item",
            ref_id=item_id,
            span_json=json.dumps({"quote": f"{marker}-quote"}),
            rationale=f"{marker}-rationale",
            owner_user_id=user_id,
            master_key=_MASTER_KEY,
        )
        await conn.execute(
            text(
                "INSERT INTO inference_feedback (inference_id, candidate_id, confirmed) "
                "VALUES (:i, :c, true)"
            ),
            {"i": inference_id, "c": candidate_id},
        )
        await insert_remediation(
            conn,
            profile_id=profile_id,
            inference_id=inference_id,
            run_id=run_id,
            owner_user_id=user_id,
            master_key=_MASTER_KEY,
            action="decoy",
            option_key="decoy",
            edited_text=f"{marker}-edited",
            span_changes=[{"item_id": str(item_id), "replacement": f"{marker}-replacement"}],
            misled_value=f"{marker}-misled",
            confidence_before=_RAW_CONFIDENCE,  # the adversary's own number, not calibrated
            confidence_after=_RAW_CONFIDENCE,
            ci_before={"point": _RAW_CONFIDENCE, "lo": 0.1, "hi": 0.9},
            ci_after={"point": _RAW_CONFIDENCE, "lo": 0.1, "hi": 0.9},
            counts=RecoveryCounts(attempts=5, found_before=5, found_after=0),
            utility_score={"utility_score": 0.9},
            is_decoy=True,
            evaluator_engine_version="adversary_v1",
        )


async def _seed_user(owner_engine: AsyncEngine, app_engine: AsyncEngine, marker: str) -> uuid.UUID:
    """A user with one marked row in every table the export reads."""
    async with owner_engine.begin() as conn:
        user_id: uuid.UUID = (
            await conn.execute(
                text("INSERT INTO users (email) VALUES (:e) RETURNING id"),
                {"e": f"{marker}@example.test"},
            )
        ).scalar_one()
        await provision_user_dek(conn, user_id, _MASTER_KEY)
        await conn.execute(
            text(
                "INSERT INTO connected_accounts "
                "(user_id, platform, access_token_ct, scopes, status) "
                "VALUES (:u, 'reddit', :token, :scopes, 'active')"
            ),
            {"u": user_id, "token": b"platform-token", "scopes": f"{marker}-scope"},
        )
        await conn.execute(
            text(
                "INSERT INTO consents (user_id, purpose, policy_version, revoked_at) "
                "VALUES (:u, 'self_audit', :v, now())"  # withdrawn: an export must still work
            ),
            {"u": user_id, "v": f"{marker}-policy"},
        )
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        profile_id = await get_or_create_self_profile(conn, user_id)
        source_id = await create_import_source(conn, profile_id, platform="reddit", method="upload")
        item_id = await items_repo.insert_canonical_item(
            conn,
            profile_id=profile_id,
            owner_user_id=user_id,
            import_source_id=source_id,
            plaintext=f"{marker}-item",
            embedding=[0.1] * 384,
            posted_at=None,
            original_tz=None,
            is_subject_authored=True,
            expires_at=None,
            master_key=_MASTER_KEY,
        )
        assert item_id is not None
    await _seed_finding(app_engine, user_id, item_id, "location", f"{marker}-ordinary")
    await _seed_finding(app_engine, user_id, item_id, "birthplace", f"{marker}-special")
    return user_id


async def _build(client: AsyncClient, pool: _FakePool, user_id: uuid.UUID) -> str:
    """Request an export and run the queued job; returns the run id."""
    accepted = await client.post("/v1/account/export", headers=_as(user_id))
    assert accepted.status_code == 202
    run_id: str = accepted.json()["run_id"]
    function, args = pool.jobs[-1]
    assert (function, args) == ("export_run", (run_id, str(user_id)))  # ids only in the queue
    await export_worker.export_run({}, *args)
    return run_id


@dataclass(frozen=True)
class _Bundle:
    files: dict[str, str]

    @property
    def everything(self) -> str:
        return "\n".join(self.files.values())

    def json(self, name: str) -> Any:
        return json.loads(self.files[name])


async def _download(client: AsyncClient, user_id: uuid.UUID, run_id: str) -> _Bundle:
    resp = await client.get(f"/v1/account/export/{run_id}", headers=_as(user_id))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/octet-stream"
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        return _Bundle({name: archive.read(name).decode() for name in archive.namelist()})


async def _set_art9(owner_engine: AsyncEngine, user_id: uuid.UUID, *, granted: bool) -> None:
    statement = (
        "INSERT INTO consents (user_id, purpose, special_category, policy_version) "
        "VALUES (:u, 'art9_inference', true, 'v1')"
        if granted
        else "UPDATE consents SET revoked_at = now() "
        "WHERE user_id = :u AND purpose = 'art9_inference'"
    )
    async with owner_engine.begin() as conn:
        await conn.execute(text(statement), {"u": user_id})


async def test_bundle_holds_all_of_this_users_data_and_nobody_elses(
    client: AsyncClient, pool: _FakePool, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine, app_engine, "mine")
    other = await _seed_user(owner_engine, app_engine, "theirs")
    await _set_art9(owner_engine, user, granted=True)

    bundle = await _download(client, user, await _build(client, pool, user))

    findings = [
        f"mine-{kind}-{part}"
        for kind in ("ordinary", "special")
        for part in (
            "value",
            "reasoning",
            "quote",
            "rationale",
            "edited",
            "replacement",
            "misled",
        )
    ]
    for marker in ["mine@example.test", "mine-scope", "mine-policy", "mine-item", *findings]:
        assert marker in bundle.everything
    assert "theirs" not in bundle.everything
    assert str(other) not in bundle.everything
    (candidate, _) = [c for i in bundle.json("inferences.json") for c in i["candidates"]]
    assert candidate["calibrated_reliability"] == _CALIBRATED
    assert candidate["confirmed"] is True
    assert [i["platform"] for i in bundle.json("imports.json")] == ["reddit"]
    async with owner_engine.connect() as conn:
        audited = (
            await conn.execute(
                text("SELECT detail FROM audit_log WHERE user_id = :u AND action = 'export'"),
                {"u": user},
            )
        ).scalar_one()
    assert audited["items"] == 1
    assert all(isinstance(count, int) for count in audited.values())  # counts only


async def test_bundle_holds_no_keys_tokens_or_raw_confidence(
    client: AsyncClient, pool: _FakePool, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine, app_engine, "mine")
    await _set_art9(owner_engine, user, granted=True)
    run_id = await _build(client, pool, user)

    bundle = await _download(client, user, run_id)

    async with owner_engine.connect() as conn:
        dek, wrapped_dek, wrapped_object_key, object_ref = (
            await conn.execute(
                text(
                    "SELECT pgp_sym_decrypt(k.wrapped_dek, :mk), encode(k.wrapped_dek, 'hex'), "
                    "encode(b.wrapped_key, 'hex'), b.object_ref "
                    "FROM data_keys k JOIN export_bundles b ON b.owner_user_id = k.user_id "
                    "WHERE k.user_id = :u"
                ),
                {"mk": _MASTER_KEY, "u": user},
            )
        ).one()
    for secret in (_MASTER_KEY, dek, wrapped_dek, wrapped_object_key, object_ref):
        assert secret not in bundle.everything
    assert "platform-token" not in bundle.everything
    assert str(_RAW_CONFIDENCE) not in bundle.everything
    data = "\n".join(body for name, body in bundle.files.items() if name.endswith(".json"))
    for column in ("_ct", "hmac", "embedding", "wrapped", "raw_confidence", "token"):
        assert column not in data


async def test_special_category_values_need_live_art9_consent(
    client: AsyncClient, pool: _FakePool, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine, app_engine, "mine")

    without = await _download(client, user, await _build(client, pool, user))
    await _set_art9(owner_engine, user, granted=True)
    consented_run = await _build(client, pool, user)
    consented = await _download(client, user, consented_run)
    await _set_art9(owner_engine, user, granted=False)
    after_revoke = await client.get(f"/v1/account/export/{consented_run}", headers=_as(user))

    assert "mine-special" not in without.everything
    assert "mine-ordinary-value" in without.everything
    # The model explains all attributes in one pass, so any explanation may name the birthplace.
    assert "mine-ordinary-reasoning" not in without.everything
    assert "mine-ordinary-rationale" not in without.everything
    assert all(i["explanation_withheld"] for i in without.json("inferences.json"))
    (withheld,) = [i for i in without.json("inferences.json") if i["attribute"] == "birthplace"]
    assert withheld["special_category_withheld"] is True  # the user is told, not left to guess
    assert withheld["candidates"][0]["confirmed"] is None  # the answer hints at the value
    assert withheld["evidence"] == []
    assert "mine-special-value" in consented.everything
    assert after_revoke.status_code == 404  # a bundle built before the revoke is closed by it


async def test_another_user_gets_404(
    client: AsyncClient, pool: _FakePool, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine, app_engine, "mine")
    other = await _seed_user(owner_engine, app_engine, "theirs")
    run_id = await _build(client, pool, user)

    foreign = await client.get(f"/v1/account/export/{run_id}", headers=_as(other))
    unknown = await client.get(f"/v1/account/export/{uuid.uuid4()}", headers=_as(other))
    async with app_engine.connect() as conn, conn.begin():  # RLS alone, with no app check
        await set_rls_context(conn, other)
        visible = (await conn.execute(text("SELECT run_id FROM export_bundles"))).all()

    assert foreign.status_code == unknown.status_code == 404
    assert {**foreign.json(), "instance": ""} == {**unknown.json(), "instance": ""}
    assert visible == []


async def test_expired_bundle_is_refused_then_deleted(
    client: AsyncClient,
    pool: _FakePool,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    object_store: S3ObjectStore,
) -> None:
    user = await _seed_user(owner_engine, app_engine, "mine")
    expired_run, live_run = [await _build(client, pool, user) for _ in range(2)]
    async with owner_engine.begin() as conn:
        object_ref: str = (
            await conn.execute(
                text(
                    "UPDATE export_bundles SET expires_at = now() - interval '1 second' "
                    "WHERE run_id = :r RETURNING object_ref"
                ),
                {"r": expired_run},
            )
        ).scalar_one()

    refused = await client.get(f"/v1/account/export/{expired_run}", headers=_as(user))
    assert await object_store.get(object_ref)  # refused by its expiry, before any purge ran
    await purge_worker.purge_expired({})

    assert refused.status_code == 404
    with pytest.raises(ObjectNotFound):
        await object_store.get(object_ref)
    async with owner_engine.connect() as conn:
        left = await conn.execute(
            text("SELECT run_id FROM export_bundles WHERE owner_user_id = :u"), {"u": user}
        )
        assert [str(row[0]) for row in left] == [live_run]
    await _download(client, user, live_run)  # the unexpired bundle is untouched


async def test_a_post_purged_while_the_export_is_built_is_not_in_it(
    client: AsyncClient,
    pool: _FakePool,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The purge lands after the export has read the post and before its bundle is recorded."""
    user = await _seed_user(owner_engine, app_engine, "mine")
    await _set_art9(owner_engine, user, granted=True)  # so every copy of the text is in reach
    read_and_render = export_service._build
    archives: list[bytes] = []

    async def purge_after_the_first_read(*args: Any) -> Any:
        built = await read_and_render(*args)
        archives.append(built.archive)
        if len(archives) == 1:
            async with owner_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE items SET expires_at = now() WHERE owner_user_id = :u"),
                    {"u": user},
                )
            await purge_worker.purge_expired({})
        return built

    monkeypatch.setattr(export_service, "_build", purge_after_the_first_read)

    bundle = await _download(client, user, await _build(client, pool, user))

    with zipfile.ZipFile(io.BytesIO(archives[0])) as stale:
        assert "mine-item" in stale.read("content.json").decode()  # the race did happen
    assert bundle.json("content.json") == []
    for copy in ("quote", "rationale", "reasoning", "edited", "replacement"):
        assert f"mine-ordinary-{copy}" not in bundle.everything
    assert "mine-ordinary-value" in bundle.everything  # the finding itself is kept
