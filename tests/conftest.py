"""Shared pytest fixtures.

A session-scoped real Postgres (pgvector/pgcrypto image) via testcontainers for the smoke check.
Each integration module provisions its own Alembic-migrated container + engines + seeding (the RLS
setup lives with the test that needs it). The T2 tracer-schema harness was retired at M1.9b — its
crypto/RLS gates now run on the production schema (test_crypto, test_rls_isolation).

`object_store` is the real S3 adapter on an empty bucket in a session-scoped SeaweedFS.
"""

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
import yaml
from aiobotocore.session import get_session
from botocore.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy
from testcontainers.postgres import PostgresContainer

from app.core.config import StorageSettings, get_deleted_login_settings
from app.storage.s3 import S3ObjectStore

# The contract tests start the app for real, and it refuses to start without valid keys. Set here,
# not read from a developer's `.env`, so the suite runs the same without one, as in CI.
os.environ["MASTER_KEY"] = "c0" * 32
os.environ["DELETED_LOGIN_HASH_KEY"] = "d0" * 32

_PG_IMAGE = "pgvector/pgvector:pg16"
_COMPOSE_FILE = Path(__file__).parent.parent / "docker-compose.yml"
_S3_PORT = 8333


@pytest.fixture(scope="session")
def postgres() -> Iterator[PostgresContainer]:
    """A real Postgres for the session-level smoke check; psycopg drives the readiness wait."""
    with PostgresContainer(
        image=_PG_IMAGE,
        username="glasshouse",
        password="glasshouse",
        dbname="glasshouse",
        driver="psycopg",
    ) as container:
        yield container


@pytest_asyncio.fixture
async def engine(postgres: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    """An async engine bound to the test container, with the app's extensions installed."""
    eng = create_async_engine(postgres.get_connection_url(driver="asyncpg"))
    async with eng.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
    yield eng
    await eng.dispose()


@pytest.fixture(scope="session")
def seaweedfs_url() -> Iterator[str]:
    """SeaweedFS started from its docker-compose definition, so the pin and flags can't drift."""
    service = yaml.safe_load(_COMPOSE_FILE.read_text())["services"]["seaweedfs"]
    with (
        DockerContainer(service["image"])
        .with_command(service["command"])
        .with_envs(**service["environment"])
        .with_exposed_ports(_S3_PORT)
        .waiting_for(HttpWaitStrategy(_S3_PORT, "/healthz"))
    ) as container:
        yield f"http://{container.get_container_host_ip()}:{container.get_exposed_port(_S3_PORT)}"


@pytest.fixture
def storage_settings(seaweedfs_url: str) -> StorageSettings:
    """The default settings on a bucket of this test's own, which does not exist yet.

    `model_construct` skips the environment, so a developer's `.env` can't redirect the tests.
    """
    return StorageSettings.model_construct(endpoint_url=seaweedfs_url, bucket=f"test-{uuid4()}")


@pytest.fixture
def object_store(storage_settings: StorageSettings) -> S3ObjectStore:
    return S3ObjectStore(storage_settings)


@pytest_asyncio.fixture
async def s3(storage_settings: StorageSettings) -> AsyncIterator[Any]:
    """The bare SDK client, for seeding and for looking at the bucket without the adapter."""
    async with get_session().create_client(
        "s3",
        endpoint_url=storage_settings.endpoint_url,
        aws_access_key_id=storage_settings.access_key_id,
        aws_secret_access_key=storage_settings.secret_access_key,
        region_name=storage_settings.region,
        config=Config(s3={"addressing_style": "path"}, max_pool_connections=32),
    ) as client:
        yield client


@pytest.fixture
def deleted_login_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Configure the hash key that creating or deleting a Clerk login needs."""
    monkeypatch.setenv("DELETED_LOGIN_HASH_KEY", "d1" * 32)
    get_deleted_login_settings.cache_clear()
    yield
    get_deleted_login_settings.cache_clear()
