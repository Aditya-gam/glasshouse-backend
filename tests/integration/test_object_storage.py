"""Integration (M5.W W0): encrypted-object envelope — round-trip, ciphertext-only, tamper, shred.

These exercise the envelope (`app.services.objects`) against the real crypto functions + a user DEK
in Postgres, with an in-memory `ObjectStore` fake standing in for S3/MinIO — so the W0 "done"
criteria (round-trip; store holds ciphertext only; a tampered object fails authentication; after the
DEK is deleted the wrapped key cannot be unwrapped) are verified here, with no object store to pull.
The S3 adapter's own conformance against MinIO is a separate test (`test_s3_object_store`).
"""

import os
import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from alembic.config import Config
from cryptography.exceptions import InvalidTag
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.core.config import get_database_settings
from app.db.crypto import provision_user_dek
from app.db.rls import set_rls_context
from app.services.objects import ObjectUnrecoverable, get_object, put_object
from app.storage.base import ObjectNotFound

_MASTER_KEY = "test-master-key-not-a-real-secret"
_PLAINTEXT = b"comments.csv: i moved to Seattle last spring and love the funiculars"


class _MemoryStore:
    """An in-memory `ObjectStore` (structural) — lets the envelope be tested without S3/MinIO."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    async def put(self, key: str, data: bytes) -> None:
        self.blobs[key] = data

    async def get(self, key: str) -> bytes:
        if key not in self.blobs:
            raise ObjectNotFound(key)
        return self.blobs[key]

    async def delete(self, key: str) -> None:
        self.blobs.pop(key, None)

    async def delete_prefix(self, prefix: str) -> None:
        for key in [k for k in self.blobs if k.startswith(prefix)]:
            del self.blobs[key]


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
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user_id = await _seed_user(owner_engine)
    store = _MemoryStore()

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        stored = await put_object(
            conn,
            store,
            owner_user_id=user_id,
            data=_PLAINTEXT,
            master_key=_MASTER_KEY,
            prefix="staging",
        )
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        recovered = await get_object(
            conn,
            store,
            key_path=stored.key_path,
            wrapped_key=stored.wrapped_key,
            master_key=_MASTER_KEY,
        )

    assert recovered == _PLAINTEXT
    assert stored.key_path.startswith(f"u/{user_id}/staging/")  # namespaced for prefix erasure


async def test_store_holds_ciphertext_only(
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user_id = await _seed_user(owner_engine)
    store = _MemoryStore()

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        stored = await put_object(
            conn, store, owner_user_id=user_id, data=_PLAINTEXT, master_key=_MASTER_KEY
        )

    blob = store.blobs[stored.key_path]
    assert _PLAINTEXT not in blob  # the plaintext never reaches the store (rule 8)
    assert b"Seattle" not in blob
    assert len(blob) > 12 + 16  # nonce + ciphertext + GCM tag, never the bare plaintext
    assert _MASTER_KEY.encode() not in stored.wrapped_key  # the key is wrapped, not stored raw


async def test_tampered_object_fails_authentication(
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user_id = await _seed_user(owner_engine)
    store = _MemoryStore()

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        stored = await put_object(
            conn, store, owner_user_id=user_id, data=_PLAINTEXT, master_key=_MASTER_KEY
        )
        corrupted = bytearray(store.blobs[stored.key_path])
        corrupted[-1] ^= 0x01  # flip a GCM tag bit
        store.blobs[stored.key_path] = bytes(corrupted)
        with pytest.raises(InvalidTag):
            await get_object(
                conn,
                store,
                key_path=stored.key_path,
                wrapped_key=stored.wrapped_key,
                master_key=_MASTER_KEY,
            )


async def test_object_unrecoverable_after_dek_deleted(
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    # crypto-shred: deleting the user's DEK makes the wrapped object key — and the object —
    # unrecoverable, even though the ciphertext blob still sits in the store.
    user_id = await _seed_user(owner_engine)
    store = _MemoryStore()
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        stored = await put_object(
            conn, store, owner_user_id=user_id, data=_PLAINTEXT, master_key=_MASTER_KEY
        )

    async with owner_engine.begin() as conn:
        await conn.execute(text("DELETE FROM data_keys WHERE user_id = :u"), {"u": user_id})

    assert store.blobs[stored.key_path]  # the blob is still present...
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        with pytest.raises(ObjectUnrecoverable):  # ...but the key can no longer be unwrapped
            await get_object(
                conn,
                store,
                key_path=stored.key_path,
                wrapped_key=stored.wrapped_key,
                master_key=_MASTER_KEY,
            )
