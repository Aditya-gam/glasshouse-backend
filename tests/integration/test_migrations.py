"""M0.4 acceptance — `alembic upgrade head` builds the full v2 schema on a fresh database.

Dedicated container (so it doesn't collide with the T2 tracer schema on the shared one).
"""

from collections.abc import Iterator

import psycopg
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.core.config import get_database_settings

_CORE_TABLES = {
    "users",
    "organizations",
    "memberships",
    "permissions",
    "role_permissions",
    "data_keys",
    "consents",
    "profiles",
    "connected_accounts",
    "import_sources",
    "items",
    "media_assets",
    "exif_findings",
    "attributes",
    "runs",
    "inferences",
    "inference_candidates",
    "inference_evidence",
    "inference_feedback",
    "run_metrics",
    "eval_labels",
    "eval_results",
    "calibration",
    "remediations",
    "audit_log",
    "alembic_version",
}
_CRYPTO_FUNCTIONS = {"encrypt_field", "decrypt_field", "provision_user_dek"}


@pytest.fixture(scope="module")
def migration_container() -> Iterator[PostgresContainer]:
    with PostgresContainer(
        image="pgvector/pgvector:pg16",
        username="glasshouse",
        password="glasshouse",
        dbname="glasshouse",
        driver="psycopg",
    ) as container:
        yield container


def test_upgrade_head_builds_schema(
    migration_container: PostgresContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", migration_container.get_connection_url(driver="asyncpg"))
    get_database_settings.cache_clear()
    try:
        command.upgrade(Config("alembic.ini"), "head")
    finally:
        get_database_settings.cache_clear()

    with psycopg.connect(
        host=migration_container.get_container_host_ip(),
        port=int(migration_container.get_exposed_port(5432)),
        user="glasshouse",
        password="glasshouse",
        dbname="glasshouse",
    ) as conn:
        tables = {
            r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
        }
        functions = {
            r[0]
            for r in conn.execute(
                "SELECT proname FROM pg_proc WHERE proname = ANY(%s)", ([*_CRYPTO_FUNCTIONS],)
            )
        }
        role = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'glasshouse_app'").fetchone()
        hnsw = conn.execute(
            "SELECT 1 FROM pg_indexes WHERE indexname = 'idx_items_embedding_hnsw'"
        ).fetchone()

    assert tables >= _CORE_TABLES, f"missing: {sorted(_CORE_TABLES - tables)}"
    assert functions == _CRYPTO_FUNCTIONS
    assert role is not None
    assert hnsw is not None


def test_0011_downgrades_and_reapplies_over_duplicate_consents(
    migration_container: PostgresContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0011 comes off cleanly, and re-applies on a database that already holds duplicate consents.

    Before the unique index nothing stopped two active rows for one purpose; the newest one wins.
    """
    monkeypatch.setenv("DATABASE_URL", migration_container.get_connection_url(driver="asyncpg"))
    get_database_settings.cache_clear()
    config = Config("alembic.ini")
    present = (
        "SELECT to_regprocedure('write_audit_event(text, jsonb)') IS NOT NULL, "
        "to_regclass('uq_consents_active') IS NOT NULL"
    )
    try:
        command.upgrade(config, "head")
        with psycopg.connect(
            host=migration_container.get_container_host_ip(),
            port=int(migration_container.get_exposed_port(5432)),
            user="glasshouse",
            password="glasshouse",
            dbname="glasshouse",
            autocommit=True,
        ) as conn:
            assert conn.execute(present).fetchone() == (True, True)

            command.downgrade(config, "0010")
            assert conn.execute(present).fetchone() == (False, False)

            conn.execute(
                "WITH u AS (INSERT INTO users DEFAULT VALUES RETURNING id) "
                "INSERT INTO consents (user_id, purpose, policy_version, granted_at) "
                "SELECT u.id, 'self_audit', v.version, v.at::timestamptz FROM u, "
                "(VALUES ('old', '2026-01-01Z'), ('new', '2026-02-01Z')) AS v(version, at)"
            )
            command.upgrade(config, "head")
            assert conn.execute(present).fetchone() == (True, True)
            active = conn.execute(
                "SELECT policy_version FROM consents WHERE revoked_at IS NULL"
            ).fetchall()
            assert active == [("new",)]
    finally:
        get_database_settings.cache_clear()


# Everything 0012 creates or changes, as Postgres itself describes it.
_FEEDBACK_SCHEMA_QUERIES = (
    "SELECT table_name, column_name, data_type, is_nullable, column_default "
    "FROM information_schema.columns "
    "WHERE table_name IN ('inference_feedback', 'inference_candidates')",
    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid::regclass::text "
    "IN ('inference_feedback', 'inference_candidates')",
    "SELECT indexname, indexdef FROM pg_indexes "
    "WHERE tablename IN ('inference_feedback', 'inference_candidates')",
    "SELECT policyname, cmd, qual, with_check FROM pg_policies "
    "WHERE tablename = 'inference_feedback'",
    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'inference_feedback'",
    "SELECT privilege_type FROM information_schema.role_table_grants "
    "WHERE table_name = 'inference_feedback' AND grantee = 'glasshouse_app'",
)


def test_inference_feedback_downgrades_and_reapplies_identically(
    migration_container: PostgresContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0012 on an existing database (its own DDL) matches a fresh one (0001's model metadata)."""
    monkeypatch.setenv("DATABASE_URL", migration_container.get_connection_url(driver="asyncpg"))
    get_database_settings.cache_clear()
    config = Config("alembic.ini")
    before_0012 = ScriptDirectory.from_config(config).get_revision("0012").down_revision
    assert isinstance(before_0012, str)

    def snapshot() -> list[set[tuple[object, ...]]]:
        with psycopg.connect(
            host=migration_container.get_container_host_ip(),
            port=int(migration_container.get_exposed_port(5432)),
            user="glasshouse",
            password="glasshouse",
            dbname="glasshouse",
        ) as conn:
            return [set(conn.execute(query)) for query in _FEEDBACK_SCHEMA_QUERIES]

    try:
        command.upgrade(config, "head")
        fresh = snapshot()
        command.downgrade(config, before_0012)
        downgraded = snapshot()
        command.upgrade(config, "head")
        reapplied = snapshot()
    finally:
        get_database_settings.cache_clear()

    assert all(fresh)  # every query found something to compare
    assert not any("inference_feedback" in str(rows) for rows in downgraded)
    assert "idx_inference_candidates_inference_id" in str(downgraded[2])  # 0001's index is back
    assert "uq_inference_candidates_inference_id_id" not in str(downgraded[1])
    assert reapplied == fresh
