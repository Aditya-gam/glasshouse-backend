"""Integration (M5.W W3): account erasure — rows, objects and key gone; others and the audit kept.

Runs `DELETE /v1/account` and the Clerk webhook's service against real Postgres and a real
SeaweedFS bucket.
"""

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.api.deps import get_object_store, get_owner_engine
from app.auth import clerk
from app.core.config import get_database_settings
from app.db.crypto import provision_user_dek
from app.db.models import Base
from app.db.rls import set_rls_context
from app.main import app
from app.services.deleted_logins import purge_deleted_logins
from app.services.erasure import erase_user
from app.services.objects import ObjectUnrecoverable, StoredObject, get_object, put_object
from app.services.webhooks import handle_clerk_event
from app.storage.base import ObjectDeleteFailed, ObjectNotFound
from app.storage.s3 import S3ObjectStore

_MASTER_KEY = "test-master-key-not-a-real-secret"
_PLAINTEXT = b"i moved to Seattle last spring"

# Tables that hold nothing about a user. Every other table must be emptied by an erasure, so a new
# table has to be added to `_SEED` (or, if it really holds no user data, here).
_REFERENCE_TABLES = {
    "attributes",
    "calibration",
    "organizations",
    "permissions",
    "role_permissions",
}
# Kept after an erasure on purpose: a keyed hash of the login. The tests below check it by itself.
_DELETED_LOGINS = "deleted_logins"

pytestmark = pytest.mark.usefixtures("deleted_login_key")

# One row in every table that can hold a user's data. `:uid` is the user; ids are per seeding.
_SEED = (
    "INSERT INTO organizations (id, clerk_org_id, name) "
    "VALUES (:org, gen_random_uuid()::text, 'org')",
    "INSERT INTO memberships (user_id, org_id, role) VALUES (:uid, :org, 'owner')",
    "INSERT INTO consents (user_id, purpose, policy_version) VALUES (:uid, 'self_audit', 'v1')",
    "INSERT INTO audit_log (user_id, action) VALUES (:uid, 'consent_granted')",
    "INSERT INTO profiles (id, type, user_id) VALUES (:profile, 'self', :uid)",
    "INSERT INTO connected_accounts (id, user_id, platform, access_token_ct, status) "
    "VALUES (:account, :uid, 'reddit', 'token', 'active')",
    "INSERT INTO import_sources (id, profile_id, platform, method, connected_account_id) "
    "VALUES (:source, :profile, 'reddit', 'connector', :account)",
    "INSERT INTO items (profile_id, owner_user_id, import_source_id, text_ct, content_hmac) "
    "VALUES (:profile, :uid, :source, 'ct', 'hmac')",
    "INSERT INTO media_assets "
    "(id, profile_id, owner_user_id, import_source_id, object_ref, content_hmac, mime) "
    "VALUES (:media, :profile, :uid, :source, 'ref', 'hmac', 'image/jpeg')",
    "INSERT INTO exif_findings (media_asset_id, finding_type, value_ct) "
    "VALUES (:media, 'gps', 'ct')",
    "INSERT INTO runs (id, profile_id, type, status) VALUES (:run, :profile, 'attack', 'queued')",
    "INSERT INTO run_metrics (run_id) VALUES (:run)",
    "INSERT INTO export_bundles "
    "(run_id, owner_user_id, object_ref, wrapped_key, includes_special_category, expires_at) "
    "VALUES (:run, :uid, 'ref', 'key', false, now())",
    "INSERT INTO eval_results (run_id, attribute_code, modality, engine_version) "
    "VALUES (:run, 'location', 'text', 'v1')",
    "INSERT INTO eval_labels (profile_id, attribute_code, true_value, modality) "
    "VALUES (:profile, 'location', '{}', 'text')",
    "INSERT INTO inferences "
    "(id, run_id, profile_id, attribute_code, modality, status, engine_version) "
    "VALUES (:inference, :run, :profile, 'location', 'text', 'inferred', 'v1')",
    "INSERT INTO inference_candidates (id, inference_id, rank, value) "
    "VALUES (:candidate, :inference, 1, '{}')",
    "INSERT INTO inference_evidence (candidate_id, ref_type, ref_id, modality, span) "
    """VALUES (:candidate, 'item', :source, 'text', '{"quote": "Seattle"}')""",
    "INSERT INTO inference_feedback (inference_id, candidate_id, confirmed) "
    "VALUES (:inference, :candidate, true)",
    "INSERT INTO remediations (profile_id, inference_id, run_id, action, span_changes) "
    "VALUES (:profile, :inference, :run, 'rewrite', '{}')",
)
_SEED_IDS = (
    "org",
    "profile",
    "account",
    "source",
    "media",
    "run",
    "inference",
    "candidate",
)


@dataclass(frozen=True)
class _SeededUser:
    id: uuid.UUID
    clerk_id: str
    stored: StoredObject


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
async def engine(container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    owner_engine = create_async_engine(container.get_connection_url(driver="asyncpg"))
    yield owner_engine
    await owner_engine.dispose()


@pytest_asyncio.fixture
async def client(engine: AsyncEngine, object_store: S3ObjectStore) -> AsyncIterator[AsyncClient]:
    app.dependency_overrides[get_owner_engine] = lambda: engine
    app.dependency_overrides[get_object_store] = lambda: object_store
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http
    app.dependency_overrides.clear()


async def _seed_user(engine: AsyncEngine, store: S3ObjectStore) -> _SeededUser:
    """A user with a row in every user-data table and one stored object."""
    clerk_id = f"user_{uuid.uuid4().hex}"
    async with engine.begin() as conn:
        user_id: uuid.UUID = (
            await conn.execute(
                text("INSERT INTO users (clerk_user_id) VALUES (:cid) RETURNING id"),
                {"cid": clerk_id},
            )
        ).scalar_one()
        await provision_user_dek(conn, user_id, _MASTER_KEY)
        ids = {name: uuid.uuid4() for name in _SEED_IDS}
        for statement in _SEED:
            values = {k: v for k, v in {**ids, "uid": user_id}.items() if f":{k}" in statement}
            await conn.execute(text(statement), values)
        await set_rls_context(conn, user_id)
        stored = await put_object(
            conn, store, owner_user_id=user_id, data=_PLAINTEXT, master_key=_MASTER_KEY
        )
    return _SeededUser(user_id, clerk_id, stored)


async def _row_counts(engine: AsyncEngine) -> dict[str, int]:
    async with engine.connect() as conn:
        return {
            name: (await conn.execute(select(func.count()).select_from(table))).scalar_one()
            for name, table in Base.metadata.tables.items()
            if name not in _REFERENCE_TABLES and name != _DELETED_LOGINS
        }


async def _deleted_logins(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        return set((await conn.execute(text("SELECT login_hmac FROM deleted_logins"))).scalars())


async def _read(engine: AsyncEngine, store: S3ObjectStore, user: _SeededUser) -> bytes:
    async with engine.connect() as conn:
        await set_rls_context(conn, user.id)
        return await get_object(
            conn,
            store,
            key_path=user.stored.key_path,
            wrapped_key=user.stored.wrapped_key,
            master_key=_MASTER_KEY,
        )


async def test_erasure_removes_everything_of_that_user_only(
    client: AsyncClient, engine: AsyncEngine, object_store: S3ObjectStore
) -> None:
    bystander = await _seed_user(engine, object_store)
    before = await _row_counts(engine)
    user = await _seed_user(engine, object_store)
    seeded = await _row_counts(engine)
    assert [t for t in before if seeded[t] == before[t]] == []  # no table escapes this test
    saved_blob = await object_store.get(user.stored.key_path)

    response = await client.delete("/v1/account", headers={"X-Dev-User-Id": str(user.id)})

    assert response.status_code == 204
    after = await _row_counts(engine)
    kept_audit = after.pop("audit_log") - before.pop("audit_log")
    assert after == before
    assert kept_audit == 2  # the earlier consent event and the erasure itself
    async with engine.connect() as conn:
        events = await conn.execute(
            text(
                "SELECT action FROM audit_log WHERE user_id IS NULL "
                "ORDER BY created_at DESC LIMIT 2"
            )
        )
        assert list(events.scalars()) == ["erase", "consent_granted"]
    with pytest.raises(ObjectNotFound):
        await object_store.get(user.stored.key_path)

    # Someone who kept both the ciphertext and the wrapped key still can't open it.
    await object_store.put(user.stored.key_path, saved_blob)
    with pytest.raises(ObjectUnrecoverable):
        await _read(engine, object_store, user)
    assert await _read(engine, object_store, bystander) == _PLAINTEXT


async def test_failed_object_deletion_leaves_the_database_unchanged(
    engine: AsyncEngine, object_store: S3ObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(engine, object_store)
    before = await _row_counts(engine)
    remembered = await _deleted_logins(engine)

    async def refuse(prefix: str) -> None:
        raise ObjectDeleteFailed("1 object(s) could not be deleted")

    with monkeypatch.context() as patched:
        patched.setattr(object_store, "delete_prefix", refuse)
        with pytest.raises(ObjectDeleteFailed):
            await erase_user(engine, object_store, user.id)

    assert await _row_counts(engine) == before  # not even the audit event
    assert await _deleted_logins(engine) == remembered
    assert await _read(engine, object_store, user) == _PLAINTEXT


async def test_repeated_calls_and_late_webhooks_change_nothing(
    client: AsyncClient,
    engine: AsyncEngine,
    object_store: S3ObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await _seed_user(engine, object_store)
    # The token stays valid after the erasure, until the frontend deletes the Clerk identity.
    monkeypatch.setattr(clerk, "verify_token", lambda token: clerk.ClerkClaims(user.clerk_id, None))
    headers = {"Authorization": "Bearer valid"}
    assert (await client.delete("/v1/account", headers=headers)).status_code == 204
    erased = await _row_counts(engine)

    assert (await client.delete("/v1/account", headers=headers)).status_code == 204
    data = {"id": user.clerk_id, "email_addresses": [{"id": "e", "email_address": "a@b.com"}]}
    # Clerk does not deliver in order, and lets a message be sent again for 30 days.
    for event_type in ("user.created", "user.deleted", "user.updated", "user.created"):
        await handle_clerk_event(engine, object_store, {"type": event_type, "data": data})

    assert await _row_counts(engine) == erased


async def test_deletion_that_overtakes_the_creation_still_wins_until_it_expires(
    engine: AsyncEngine, object_store: S3ObjectStore
) -> None:
    data = {"id": f"user_{uuid.uuid4().hex}"}
    before = await _row_counts(engine)
    known = await _deleted_logins(engine)

    await handle_clerk_event(engine, object_store, {"type": "user.deleted", "data": data})
    await handle_clerk_event(engine, object_store, {"type": "user.created", "data": data})

    assert await _row_counts(engine) == before
    (login_hmac,) = await _deleted_logins(engine) - known
    assert data["id"] not in login_hmac  # a hash, not the id

    async with engine.begin() as conn:
        days_left = await conn.execute(
            text(
                "SELECT extract(day FROM expires_at - now()) FROM deleted_logins "
                "WHERE login_hmac = :h"
            ),
            {"h": login_hmac},
        )
        assert days_left.scalar_one() == 29  # 30 days, less the moments since
        await conn.execute(
            text("UPDATE deleted_logins SET expires_at = now() WHERE login_hmac = :h"),
            {"h": login_hmac},
        )
    assert await purge_deleted_logins(engine) == 1
    assert login_hmac not in await _deleted_logins(engine)
