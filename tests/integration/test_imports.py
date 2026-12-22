"""Integration (W2): upload an export, process it, read the result.

Real Postgres (app role + RLS), the real S3 adapter on SeaweedFS, and the worker task called with
the job the route queued. Only Redis and the embedding model are faked.
"""

import asyncio
import io
import json
import logging
import os
import uuid
import zipfile
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.api.deps import (
    get_app_engine,
    get_arq_pool,
    get_master_key,
    get_object_store,
    get_owner_engine,
)
from app.core.config import (
    ImportSettings,
    StorageSettings,
    get_consent_settings,
    get_database_settings,
)
from app.main import app
from app.retrieval.embedder import EMBEDDING_DIM
from app.services.imports import stage_upload
from app.storage.s3 import S3ObjectStore
from app.workers import ingestion as ingestion_worker

_MASTER_KEY = "test-master-key-not-a-real-secret"
_STRANGER = "words a stranger wrote"

type _File = tuple[str, bytes]


class _FakeEmbedder:
    dimension = EMBEDDING_DIM

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[float((len(t) + i) % 7) for i in range(EMBEDDING_DIM)] for t in texts]


class _FakePool:
    """Records the queued jobs; the tests hand them to the worker themselves."""

    def __init__(self) -> None:
        self.jobs: list[tuple[str, ...]] = []
        self.down = False

    async def enqueue_job(self, *args: str, _job_id: str) -> None:
        if self.down:
            raise ConnectionError
        self.jobs.append(args)


@pytest.fixture(scope="module")
def imports_container() -> Iterator[PostgresContainer]:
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
async def owner_engine(imports_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(imports_container.get_connection_url(driver="asyncpg"))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def app_engine(imports_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    host = imports_container.get_container_host_ip()
    port = imports_container.get_exposed_port(5432)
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
    app.dependency_overrides |= {
        get_app_engine: lambda: app_engine,
        get_owner_engine: lambda: owner_engine,
        get_object_store: lambda: object_store,
        get_arq_pool: lambda: pool,
        get_master_key: lambda: _MASTER_KEY,
    }
    monkeypatch.setattr(ingestion_worker, "app_engine", app_engine)
    monkeypatch.setattr(ingestion_worker, "owner_engine", owner_engine)
    monkeypatch.setattr(ingestion_worker, "default_object_store", lambda: object_store)
    monkeypatch.setattr(ingestion_worker, "default_embedder", _FakeEmbedder)
    monkeypatch.setattr("app.db.crypto.get_master_key", lambda: _MASTER_KEY)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client:
        yield test_client
    app.dependency_overrides.clear()


async def _seed_user(owner_engine: AsyncEngine, *, consented: bool = True) -> uuid.UUID:
    """A user as sign-up leaves them: no data key yet, the first upload creates it."""
    async with owner_engine.begin() as conn:
        user_id: uuid.UUID = (
            await conn.execute(text("INSERT INTO users DEFAULT VALUES RETURNING id"))
        ).scalar_one()
        if consented:
            await conn.execute(
                text(
                    "INSERT INTO consents (user_id, purpose, policy_version) "
                    "VALUES (:u, 'self_audit', :v)"
                ),
                {"u": user_id, "v": get_consent_settings().current_policy_version},
            )
    return user_id


async def _upload(
    client: AsyncClient,
    user_id: uuid.UUID,
    platform: str,
    files: list[_File],
    *,
    key: str | None = None,
) -> Response:
    headers = {"X-Dev-User-Id": str(user_id)} | ({"Idempotency-Key": key} if key else {})
    return await client.post(
        "/v1/imports",
        data={"platform": platform},
        files=[("files", file) for file in files],
        headers=headers,
    )


async def _work(pool: _FakePool) -> None:
    """Run the one queued job, as arq would on its first attempt."""
    ((name, run_id, user_id),) = pool.jobs
    assert name == "ingestion_run"
    await ingestion_worker.ingestion_run({"job_try": 1}, run_id, user_id)


async def _list(client: AsyncClient, user_id: uuid.UUID) -> list[dict[str, Any]]:
    resp = await client.get("/v1/imports", headers={"X-Dev-User-Id": str(user_id)})
    assert resp.status_code == 200
    items: list[dict[str, Any]] = resp.json()["items"]
    return items


async def _stored_texts(owner_engine: AsyncEngine, user_id: uuid.UUID) -> set[str]:
    async with owner_engine.connect() as conn:
        result = await conn.execute(
            text("SELECT decrypt_field(:u, text_ct, :mk) FROM items WHERE owner_user_id = :u"),
            {"u": user_id, "mk": _MASTER_KEY},
        )
        return set(result.scalars())


async def _staged_objects(s3: Any, settings: StorageSettings) -> int:
    """How many objects the bucket holds (it is created by the first upload)."""
    buckets = (await s3.list_buckets())["Buckets"]
    if settings.bucket not in {bucket["Name"] for bucket in buckets}:
        return 0
    count: int = (await s3.list_objects_v2(Bucket=settings.bucket))["KeyCount"]
    return count


def _tweets(part: int, *texts: str) -> bytes:
    tweets = [
        {"tweet": {"full_text": t, "created_at": "Wed Jan 15 12:34:56 +0000 2023"}} for t in texts
    ]
    return f"window.YTD.tweets.part{part} = {json.dumps(tweets)}".encode()


def _zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


async def test_multi_part_x_import_keeps_only_what_the_user_wrote(
    client: AsyncClient,
    pool: _FakePool,
    owner_engine: AsyncEngine,
    s3: Any,
    storage_settings: StorageSettings,
) -> None:
    user_id = await _seed_user(owner_engine)
    files = [
        ("tweets-part2.js", _tweets(2, "Third part.", f"RT @stranger: {_STRANGER}")),
        ("tweets.js", _tweets(0, "First part.", f"So true RT @stranger: {_STRANGER}")),
        ("tweets-part1.js", _tweets(1, "Second\x00 part \ud83d.")),
    ]

    resp = await _upload(client, user_id, "x", files)
    staged = await _staged_objects(s3, storage_settings)
    queued = await _list(client, user_id)
    await _work(pool)
    (finished,) = await _list(client, user_id)

    assert resp.status_code == 202
    assert staged == 1
    assert [(i["status"], i["kept_count"], i["dropped_count"]) for i in queued] == [
        ("queued", None, None)
    ]
    assert finished["run_id"] == resp.json()["run_id"]
    assert (finished["platform"], finished["status"]) == ("x", "succeeded")
    assert (finished["kept_count"], finished["dropped_count"]) == (4, 1)
    # the retweet is gone, and so is the quoted half of the tweet that commented on one
    assert await _stored_texts(owner_engine, user_id) == {
        "First part.",
        "Second part ?.",  # characters Postgres rejects don't fail the import
        "Third part.",
        "So true",
    }
    assert await _staged_objects(s3, storage_settings) == 0


async def test_reddit_zip_import(
    client: AsyncClient,
    pool: _FakePool,
    owner_engine: AsyncEngine,
    s3: Any,
    storage_settings: StorageSettings,
) -> None:
    user_id = await _seed_user(owner_engine)
    archive = _zip(
        {
            "saved_posts.csv": f"id,date,title,body\ns1,,Saved,{_STRANGER}\n",
            "comments.csv": "id,date,body\nc1,2023-01-15 12:34:56 UTC,My comment.\n",
            "posts.csv": "id,date,title,body\np1,2023-02-01 09:00:00 UTC,My post,Its body.\n",
        }
    )

    resp = await _upload(client, user_id, "reddit", [("export.zip", archive)])
    await _work(pool)
    (finished,) = await _list(client, user_id)

    assert resp.status_code == 202
    assert (finished["status"], finished["kept_count"], finished["dropped_count"]) == (
        "succeeded",
        2,
        0,
    )
    assert await _stored_texts(owner_engine, user_id) == {"My comment.", "My post Its body."}
    assert await _staged_objects(s3, storage_settings) == 0


async def test_unreadable_export_fails_and_leaves_nothing_behind(
    client: AsyncClient,
    pool: _FakePool,
    owner_engine: AsyncEngine,
    s3: Any,
    storage_settings: StorageSettings,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    # Alembic's logging config (run by the container fixture) disables loggers that already exist.
    monkeypatch.setattr(ingestion_worker.logger, "disabled", False)
    user_id = await _seed_user(owner_engine)
    truncated = _tweets(0, "Mine.", f"RT @stranger: {_STRANGER}")[:-1]

    await _upload(client, user_id, "x", [("tweets.js", truncated)])
    await _work(pool)
    (finished,) = await _list(client, user_id)

    assert finished["status"] == "failed"
    assert await _stored_texts(owner_engine, user_id) == set()
    assert await _staged_objects(s3, storage_settings) == 0
    assert "UnreadableExportError" in caplog.text  # the failure is logged, by type only
    assert _STRANGER not in caplog.text


async def test_sweep_closes_an_import_whose_job_was_lost(
    client: AsyncClient,
    owner_engine: AsyncEngine,
    s3: Any,
    storage_settings: StorageSettings,
) -> None:
    user_id = await _seed_user(owner_engine)
    await _upload(client, user_id, "x", [("tweets.js", _tweets(0, "Mine."))])

    await ingestion_worker.staging_sweep({})  # still young enough to be waiting for its job
    waiting = (
        (await _list(client, user_id))[0]["status"],
        await _staged_objects(s3, storage_settings),
    )
    async with owner_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET created_at = now() - interval '7 hours'"))
    await ingestion_worker.staging_sweep({})
    swept = (await _list(client, user_id))[0]["status"], await _staged_objects(s3, storage_settings)

    assert (waiting, swept) == (("queued", 1), ("failed", 0))


async def test_upload_without_consent_is_refused_before_its_body_is_read(
    client: AsyncClient,
    pool: _FakePool,
    owner_engine: AsyncEngine,
    s3: Any,
    storage_settings: StorageSettings,
) -> None:
    user_id = await _seed_user(owner_engine, consented=False)
    chunks_read = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal chunks_read
        chunks_read += 1
        yield b"--b--"

    resp = await client.post(
        "/v1/imports",
        content=body(),
        headers={
            "X-Dev-User-Id": str(user_id),
            "Content-Type": "multipart/form-data; boundary=b",
        },
    )

    assert (resp.status_code, chunks_read) == (403, 0)
    assert (pool.jobs, await _list(client, user_id)) == ([], [])
    assert await _staged_objects(s3, storage_settings) == 0


async def test_consent_withdrawn_while_queued_stops_processing(
    client: AsyncClient,
    pool: _FakePool,
    owner_engine: AsyncEngine,
    s3: Any,
    storage_settings: StorageSettings,
) -> None:
    user_id = await _seed_user(owner_engine)
    await _upload(client, user_id, "x", [("tweets.js", _tweets(0, "Mine."))])
    async with owner_engine.begin() as conn:
        await conn.execute(
            text("UPDATE consents SET revoked_at = now() WHERE user_id = :u"), {"u": user_id}
        )

    await _work(pool)
    (finished,) = await _list(client, user_id)

    assert finished["status"] == "failed"
    assert await _stored_texts(owner_engine, user_id) == set()
    assert await _staged_objects(s3, storage_settings) == 0


async def test_queue_outage_leaves_nothing_behind_and_can_be_retried(
    client: AsyncClient,
    pool: _FakePool,
    owner_engine: AsyncEngine,
    s3: Any,
    storage_settings: StorageSettings,
) -> None:
    user_id = await _seed_user(owner_engine)
    files = [("tweets.js", _tweets(0, "Mine."))]

    pool.down = True
    refused = await _upload(client, user_id, "x", files, key="k")
    left_behind = (await _list(client, user_id), await _staged_objects(s3, storage_settings))
    pool.down = False
    retried = await _upload(client, user_id, "x", files, key="k")

    assert (refused.status_code, left_behind) == (503, ([], 0))
    assert (retried.status_code, retried.json()["status"], len(pool.jobs)) == (202, "queued", 1)


@pytest.mark.parametrize(
    ("limits", "upload"),
    [
        pytest.param(
            {"max_upload_bytes": 1000}, ("tweets.js", _tweets(0, "a" * 1000)), id="over-the-cap"
        ),
        pytest.param(  # past the framing allowance too, so it is refused while streaming
            {"max_upload_bytes": 1000}, ("tweets.js", _tweets(0, "a" * 100_000)), id="far-over"
        ),
        pytest.param(
            {"max_uncompressed_bytes": 1_000_000},
            ("export.zip", _zip({"data/tweets.js": "0" * 1_000_001})),
            id="zip-bomb",
        ),
        pytest.param(
            {"max_members": 10},
            ("export.zip", _zip({"data/tweets.js": "[]"} | {f"{n}.txt": "" for n in range(10)})),
            id="too-many-members",
        ),
    ],
)
async def test_oversized_upload_is_refused(
    client: AsyncClient,
    pool: _FakePool,
    owner_engine: AsyncEngine,
    s3: Any,
    storage_settings: StorageSettings,
    monkeypatch: pytest.MonkeyPatch,
    limits: dict[str, int],
    upload: _File,
) -> None:
    monkeypatch.setattr(
        "app.api.v1.imports.get_import_settings",
        lambda: ImportSettings.model_construct().model_copy(update=limits),
    )
    user_id = await _seed_user(owner_engine)

    resp = await _upload(client, user_id, "x", [upload])

    assert resp.status_code == 413
    assert (pool.jobs, await _list(client, user_id)) == ([], [])
    assert await _staged_objects(s3, storage_settings) == 0


async def test_large_upload_never_touches_the_disk(
    client: AsyncClient,
    owner_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Multipart parsers keep small files in memory and move larger ones to a plaintext temp file.
    temp_files: list[object] = []
    monkeypatch.setattr("tempfile.TemporaryFile", lambda *args, **_: temp_files.append(args))
    user_id = await _seed_user(owner_engine)

    resp = await _upload(client, user_id, "x", [("tweets.js", _tweets(0, "a" * 3_000_000))])

    assert (resp.status_code, temp_files) == (202, [])


async def test_simultaneous_first_uploads_share_one_profile(
    app_engine: AsyncEngine,
    owner_engine: AsyncEngine,
    object_store: S3ObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two API processes, so the per-process upload slot can't keep them apart."""
    user_id = await _seed_user(owner_engine)
    real_put = object_store.put

    async def slow_put(key: str, data: bytes) -> None:
        await asyncio.sleep(0.3)  # keeps the first upload uncommitted while the second one runs
        await real_put(key, data)

    monkeypatch.setattr(object_store, "put", slow_put)

    await asyncio.gather(
        *(
            stage_upload(
                app_engine,
                owner_engine,
                object_store,
                user_id=user_id,
                platform="x",
                bundle=b"bundle",
                idempotency_key=None,
                master_key=_MASTER_KEY,
            )
            for _ in range(2)
        )
    )

    async with owner_engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT p.id, count(s.id) FROM profiles p "
                "LEFT JOIN import_sources s ON s.profile_id = p.id "
                "WHERE p.user_id = :u AND p.type = 'self' GROUP BY p.id"
            ),
            {"u": user_id},
        )
        assert [row[1] for row in result] == [2]  # one profile, holding both uploads


async def test_another_users_imports_are_out_of_reach(
    client: AsyncClient, pool: _FakePool, owner_engine: AsyncEngine
) -> None:
    owner, other = await _seed_user(owner_engine), await _seed_user(owner_engine)
    files = [("tweets.js", _tweets(0, "Mine."))]

    first = await _upload(client, owner, "x", files, key="same-key")
    repeated = await _upload(client, owner, "x", files, key="same-key")
    (owned,) = await _list(client, owner)
    others_view = await client.get(
        f"/v1/imports/{owned['id']}", headers={"X-Dev-User-Id": str(other)}
    )
    owners_view = await client.get(
        f"/v1/imports/{owned['id']}", headers={"X-Dev-User-Id": str(owner)}
    )
    others_list = await _list(client, other)
    others_upload = await _upload(client, other, "x", files, key="same-key")

    assert repeated.json() == first.json()  # a retry: same run, queued once
    assert (owners_view.status_code, others_view.status_code) == (200, 404)
    assert others_list == []
    # the same key from someone else is their own new run, not a match or a collision
    assert others_upload.status_code == 202
    assert others_upload.json()["run_id"] != first.json()["run_id"]
    assert len(pool.jobs) == 2
