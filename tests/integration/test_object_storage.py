"""Integration (M5.W W0): encrypted-object envelope — round-trip, ciphertext-only, tamper, shred.

The envelope (`app.services.objects`) end to end: the real crypto functions + a user DEK in
Postgres, and the real S3 adapter on a SeaweedFS bucket. The adapter's own behaviour is covered by
`test_s3_object_store`.
"""

import os
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest
import pytest_asyncio
from alembic.config import Config
from cryptography.exceptions import InvalidTag
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.core.config import StorageSettings, get_database_settings
from app.db.crypto import provision_user_dek
from app.db.rls import set_rls_context
from app.services.objects import ObjectUnrecoverable, delete_object, get_object, put_object
from app.storage.base import ObjectNotFound
from app.storage.s3 import S3ObjectStore

_MASTER_KEY = "test-master-key-not-a-real-secret"
_PLAINTEXT = b"comments.csv: i moved to Seattle last spring and love the funiculars"


@pytest.fixture(scope="module")
def container() -> Iterator[PostgresContainer]:
    with PostgresContainer(
        image="pgvector/pgvector:pg16",
        username="glasshouse",
        password="glasshouse",
        dbname="glasshouse",
        driver="psycopg",
    ) as pg:
        os.environ["DATABASE_URL"] = pg.get_connection_url(driver="asyncpg")
        get_database_settings.cache_clear()
        try:
            command.upgrade(Config("alembic.ini"), "head")
        finally:
            get_database_settings.cache_clear()
        yield pg


@pytest_asyncio.fixture
async def owner_engine(container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(container.get_connection_url(driver="asyncpg"))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def app_engine(container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    host = container.get_container_host_ip()
    port = container.get_exposed_port(5432)
    url = f"postgresql+asyncpg://glasshouse_app:glasshouse_app@{host}:{port}/glasshouse"
    engine = create_async_engine(url)
    yield engine
    await engine.dispose()


async def _seed_user(owner_engine: AsyncEngine) -> uuid.UUID:
    async with owner_engine.begin() as conn:
        user_id: uuid.UUID = (
            await conn.execute(text("INSERT INTO users DEFAULT VALUES RETURNING id"))
        ).scalar_one()
        await provision_user_dek(conn, user_id, _MASTER_KEY)
    return user_id


async def test_round_trips_and_namespaces_by_user(
    owner_engine: AsyncEngine, app_engine: AsyncEngine, object_store: S3ObjectStore
) -> None:
    user_id = await _seed_user(owner_engine)

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        stored = await put_object(
            conn,
            object_store,
            owner_user_id=user_id,
            data=_PLAINTEXT,
            master_key=_MASTER_KEY,
            prefix="staging",
        )
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        recovered = await get_object(
            conn,
            object_store,
            key_path=stored.key_path,
            wrapped_key=stored.wrapped_key,
            master_key=_MASTER_KEY,
        )

    assert recovered == _PLAINTEXT
    assert stored.key_path.startswith(f"u/{user_id}/staging/")  # namespaced for prefix erasure


async def test_store_holds_ciphertext_only(
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    object_store: S3ObjectStore,
    storage_settings: StorageSettings,
    s3: Any,
) -> None:
    user_id = await _seed_user(owner_engine)

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        stored = await put_object(
            conn, object_store, owner_user_id=user_id, data=_PLAINTEXT, master_key=_MASTER_KEY
        )

    bucket = await s3.list_objects_v2(Bucket=storage_settings.bucket)
    assert [obj["Key"] for obj in bucket["Contents"]] == [stored.key_path]  # nothing else is there
    blob = await object_store.get(stored.key_path)
    assert _PLAINTEXT not in blob  # the plaintext never reaches the store (rule 8)
    assert b"Seattle" not in blob
    assert len(blob) > 12 + 16  # nonce + ciphertext + GCM tag, never the bare plaintext
    assert _MASTER_KEY.encode() not in stored.wrapped_key  # the key is wrapped, not stored raw


@pytest.mark.parametrize(
    "tamper",
    [
        lambda blob: blob[:-1] + bytes([blob[-1] ^ 0x01]),
        lambda blob: bytes([blob[0] ^ 0x01]) + blob[1:],
        lambda blob: blob[:-1],
        lambda blob: b"",
    ],
    ids=["tag-bit-flipped", "nonce-bit-flipped", "truncated", "emptied"],
)
async def test_tampered_object_fails_authentication(
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    object_store: S3ObjectStore,
    tamper: Callable[[bytes], bytes],
) -> None:
    user_id = await _seed_user(owner_engine)

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        stored = await put_object(
            conn, object_store, owner_user_id=user_id, data=_PLAINTEXT, master_key=_MASTER_KEY
        )
        await object_store.put(stored.key_path, tamper(await object_store.get(stored.key_path)))
        with pytest.raises(InvalidTag):
            await get_object(
                conn,
                object_store,
                key_path=stored.key_path,
                wrapped_key=stored.wrapped_key,
                master_key=_MASTER_KEY,
            )


async def test_object_unrecoverable_after_dek_deleted(
    owner_engine: AsyncEngine, app_engine: AsyncEngine, object_store: S3ObjectStore
) -> None:
    # crypto-shred: deleting the user's DEK makes the wrapped object key — and the object —
    # unrecoverable, even though the ciphertext blob still sits in the store.
    user_id = await _seed_user(owner_engine)
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        stored = await put_object(
            conn, object_store, owner_user_id=user_id, data=_PLAINTEXT, master_key=_MASTER_KEY
        )

    async with owner_engine.begin() as conn:
        await conn.execute(text("DELETE FROM data_keys WHERE user_id = :u"), {"u": user_id})

    assert await object_store.get(stored.key_path)  # the blob is still present...
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        with pytest.raises(ObjectUnrecoverable):  # ...but the key can no longer be unwrapped
            await get_object(
                conn,
                object_store,
                key_path=stored.key_path,
                wrapped_key=stored.wrapped_key,
                master_key=_MASTER_KEY,
            )


async def test_another_user_cannot_open_the_object(
    owner_engine: AsyncEngine, app_engine: AsyncEngine, object_store: S3ObjectStore
) -> None:
    # Even holding both the path and the wrapped key: unwrapping uses the caller's own DEK.
    owner_id, intruder_id = await _seed_user(owner_engine), await _seed_user(owner_engine)
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, owner_id)
        stored = await put_object(
            conn, object_store, owner_user_id=owner_id, data=_PLAINTEXT, master_key=_MASTER_KEY
        )

    async with app_engine.connect() as conn:
        await set_rls_context(conn, intruder_id)
        with pytest.raises(DBAPIError, match="Wrong key"):
            await get_object(
                conn,
                object_store,
                key_path=stored.key_path,
                wrapped_key=stored.wrapped_key,
                master_key=_MASTER_KEY,
            )


async def test_deleted_object_is_gone_from_the_store(
    owner_engine: AsyncEngine, app_engine: AsyncEngine, object_store: S3ObjectStore
) -> None:
    user_id = await _seed_user(owner_engine)
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        stored = await put_object(
            conn, object_store, owner_user_id=user_id, data=_PLAINTEXT, master_key=_MASTER_KEY
        )

    await delete_object(object_store, key_path=stored.key_path)

    with pytest.raises(ObjectNotFound):
        await object_store.get(stored.key_path)


async def test_user_without_a_dek_stores_nothing(
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    object_store: S3ObjectStore,
    storage_settings: StorageSettings,
    s3: Any,
) -> None:
    # An erased user's late upload must fail before any blob is written: nothing would delete it.
    user_id = await _seed_user(owner_engine)
    async with owner_engine.begin() as conn:
        await conn.execute(text("DELETE FROM data_keys WHERE user_id = :u"), {"u": user_id})

    async with app_engine.connect() as conn:
        await set_rls_context(conn, user_id)
        with pytest.raises(DBAPIError):
            await put_object(
                conn, object_store, owner_user_id=user_id, data=_PLAINTEXT, master_key=_MASTER_KEY
            )

    # This test's bucket is created by its first upload, so no bucket means nothing was uploaded.
    buckets = await s3.list_buckets()
    assert storage_settings.bucket not in {bucket["Name"] for bucket in buckets["Buckets"]}
