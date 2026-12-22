"""Schemathesis over the live account routes (W1) — fuzzed against a real, migrated database.

`test_contract` covers the routes that answer without a database; these read and write one.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
import schemathesis
from alembic.config import Config
from hypothesis import settings
from schemathesis import Case
from schemathesis.specs.openapi.checks import (
    content_type_conformance,
    response_schema_conformance,
    status_code_conformance,
)
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.api.deps import get_app_engine
from app.core.config import get_database_settings
from app.main import app

_schema = schemathesis.openapi.from_asgi("/openapi.json", app)
_account = _schema.include(path_regex=r"^/v1/account/(consents|retention)").include(
    path="/v1/account", method="GET"
)
_CHECKS = [response_schema_conformance, status_code_conformance, content_type_conformance]


@pytest.fixture(scope="module")
def account_user() -> Iterator[uuid.UUID]:
    """A seeded user on a migrated container, with the app bound to it on the app role."""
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
        host, port = container.get_container_host_ip(), container.get_exposed_port(5432)
        user_id = uuid.uuid4()
        with psycopg.connect(
            host=host,
            port=int(port),
            user="glasshouse",
            password="glasshouse",
            dbname="glasshouse",
        ) as conn:
            conn.execute("INSERT INTO users (id) VALUES (%s)", (user_id,))
        # NullPool: each fuzzed call runs on its own event loop, and asyncpg connections can't move.
        engine = create_async_engine(
            f"postgresql+asyncpg://glasshouse_app:glasshouse_app@{host}:{port}/glasshouse",
            poolclass=NullPool,
        )
        app.dependency_overrides[get_app_engine] = lambda: engine
        yield user_id
        app.dependency_overrides.pop(get_app_engine)


@_account.parametrize()
@settings(max_examples=15, deadline=None)
def test_live_account_routes_conform(case: Case[Any], account_user: uuid.UUID) -> None:
    response = case.call_and_validate(headers={"X-Dev-User-Id": str(account_user)}, checks=_CHECKS)
    assert response.status_code != 501  # the stubs are gone
