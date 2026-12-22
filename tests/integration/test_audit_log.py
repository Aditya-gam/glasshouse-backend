"""W1 mandatory gate — `audit_log` is append-only for the app role (write-paths D6).

The app role holds no privilege on the table; its one way in is `write_audit_event`, which stamps
the RLS context's user. Real Alembic schema, app role.
"""

import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.core.config import get_database_settings
from app.db.rls import set_rls_context
from app.repositories.audit_log import write_audit_event


@pytest.fixture(scope="module")
def audit_container() -> Iterator[PostgresContainer]:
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
async def owner_engine(audit_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(audit_container.get_connection_url(driver="asyncpg"))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def app_engine(audit_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    host = audit_container.get_container_host_ip()
    port = audit_container.get_exposed_port(5432)
    url = f"postgresql+asyncpg://glasshouse_app:glasshouse_app@{host}:{port}/glasshouse"
    engine = create_async_engine(url)
    yield engine
    await engine.dispose()


async def _seed_user(engine: AsyncEngine) -> uuid.UUID:
    async with engine.begin() as conn:
        user_id: uuid.UUID = (
            await conn.execute(text("INSERT INTO users DEFAULT VALUES RETURNING id"))
        ).scalar_one()
        return user_id


async def _event_count(engine: AsyncEngine, user_id: uuid.UUID) -> int:
    async with engine.connect() as conn:
        count: int = (
            await conn.execute(
                text("SELECT count(*) FROM audit_log WHERE user_id = :u"), {"u": user_id}
            )
        ).scalar_one()
        return count


async def test_event_is_recorded_for_the_scoped_user(
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user = await _seed_user(owner_engine)

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user)
        await write_audit_event(conn, "consent_granted", {"purpose": "self_audit"})

    async with owner_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT action, detail, created_at FROM audit_log WHERE user_id = :u"),
                {"u": user},
            )
        ).one()
    assert (row[0], row[1]) == ("consent_granted", {"purpose": "self_audit"})
    assert row[2] is not None


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO audit_log (user_id, action) VALUES (app_user_id(), 'erase')",
        "UPDATE audit_log SET action = 'erase'",
        "DELETE FROM audit_log",
        "TRUNCATE audit_log",
        "SELECT id FROM audit_log",
    ],
)
async def test_app_role_cannot_touch_the_table_directly(
    owner_engine: AsyncEngine, app_engine: AsyncEngine, statement: str
) -> None:
    user = await _seed_user(owner_engine)
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user)
        await write_audit_event(conn, "consent_granted", {"purpose": "self_audit"})

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user)
        with pytest.raises(DBAPIError, match="permission denied for table audit_log"):
            await conn.execute(text(statement))

    assert await _event_count(owner_engine, user) == 1


async def test_event_without_a_user_context_is_refused(app_engine: AsyncEngine) -> None:
    async with app_engine.connect() as conn, conn.begin():
        with pytest.raises(DBAPIError, match="requires a user context"):
            await write_audit_event(conn, "consent_granted", {"purpose": "self_audit"})


async def test_only_the_app_role_is_granted_execute(owner_engine: AsyncEngine) -> None:
    """Postgres grants EXECUTE to PUBLIC on every new function unless it is revoked."""
    query = text(
        "SELECT has_function_privilege(:role, 'write_audit_event(text, jsonb)', 'EXECUTE')"
    )
    async with owner_engine.connect() as conn:
        assert (await conn.execute(query, {"role": "glasshouse_app"})).scalar_one() is True
        assert (await conn.execute(query, {"role": "public"})).scalar_one() is False


async def test_a_temp_table_cannot_shadow_the_real_audit_log(
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    """Temp schemas are searched first by default, so an unqualified name in a SECURITY DEFINER
    function could be redirected to a caller-owned table (and run its triggers as the owner)."""
    user = await _seed_user(owner_engine)

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user)
        await conn.execute(
            text("CREATE TEMP TABLE audit_log (user_id uuid, action text, detail jsonb)")
        )
        await conn.execute(text("GRANT ALL ON pg_temp.audit_log TO PUBLIC"))
        await write_audit_event(conn, "consent_revoked", {"purpose": "self_audit"})
        await conn.execute(text("DROP TABLE pg_temp.audit_log"))

    assert await _event_count(owner_engine, user) == 1
