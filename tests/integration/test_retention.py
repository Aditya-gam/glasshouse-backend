"""Integration (W4): expired content is deleted everywhere it was copied to; findings stay.

Runs the scheduled purge against real Postgres and a real SeaweedFS bucket, and reads the result
through the API as the screens do.
"""

import json
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.api.deps import get_app_engine
from app.core.config import get_consent_settings, get_database_settings
from app.db.crypto import provision_user_dek
from app.db.models import Base
from app.db.rls import scoped_transaction
from app.domain.output_schema import (
    AttributeGuess,
    Candidate,
    Confidence,
    Evidence,
    GeoHierValue,
    Span,
)
from app.domain.remediation import RecoveryCounts
from app.ingestion.canonical import CanonicalTextItem
from app.main import app
from app.repositories import export_bundles as bundles_repo
from app.repositories import inferences as inferences_repo
from app.repositories import users as users_repo
from app.repositories.profiles import get_or_create_self_profile
from app.repositories.remediations import insert_remediation
from app.repositories.runs import get_run, insert_run_v2
from app.retrieval.embedder import EMBEDDING_DIM
from app.services.inference import persist_attribute_guess, run_text_attack
from app.services.ingestion import PersistResult, persist_items
from app.services.objects import put_object
from app.storage.base import ObjectNotFound
from app.storage.s3 import S3ObjectStore
from app.workers import purge as purge_worker

_MASTER_KEY = "test-master-key-not-a-real-secret"
_OLD = "coffee near Pike Place"
_NEW = "a run around Green Lake"


class _FakeEmbedder:
    dimension = EMBEDDING_DIM

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * EMBEDDING_DIM for _ in texts]


class _UnusedModel:
    """Stands in for every model-backed dependency of an audit that must not call one."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"{name} was called")


@dataclass(frozen=True)
class _Audit:
    """One user's posts and what an audit, an edit suggestion and an export made of them."""

    user_id: uuid.UUID
    inference_id: uuid.UUID
    run_id: uuid.UUID
    export_ref: str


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
    host, port = container.get_container_host_ip(), container.get_exposed_port(5432)
    engine = create_async_engine(
        f"postgresql+asyncpg://glasshouse_app:glasshouse_app@{host}:{port}/glasshouse"
    )
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def client(
    app_engine: AsyncEngine,
    owner_engine: AsyncEngine,
    object_store: S3ObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncClient]:
    app.dependency_overrides[get_app_engine] = lambda: app_engine
    monkeypatch.setattr(purge_worker, "owner_engine", owner_engine)
    monkeypatch.setattr(purge_worker, "default_object_store", lambda: object_store)
    for module in ("inferences", "remediations"):
        monkeypatch.setattr(f"app.api.v1.{module}.get_master_key", lambda: _MASTER_KEY)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http
    app.dependency_overrides.clear()


def _as(user_id: uuid.UUID) -> dict[str, str]:
    return {"X-Dev-User-Id": str(user_id)}


async def _seed_user(owner_engine: AsyncEngine) -> uuid.UUID:
    async with owner_engine.begin() as conn:
        user_id: uuid.UUID = (
            await conn.execute(text("INSERT INTO users DEFAULT VALUES RETURNING id"))
        ).scalar_one()
        await provision_user_dek(conn, user_id, _MASTER_KEY)
        await conn.execute(
            text(
                "INSERT INTO consents (user_id, purpose, policy_version) VALUES "
                "(:u, 'self_audit', :v), "
                "(:u, 'art9_inference', :v)"  # so that the reads show explanations
            ),
            {"u": user_id, "v": get_consent_settings().current_policy_version},
        )
    return user_id


async def _import(conn: AsyncConnection, user_id: uuid.UUID) -> PersistResult:
    """Store the two posts, as an upload does."""
    return await persist_items(
        conn,
        _FakeEmbedder(),
        owner_user_id=user_id,
        items=[
            CanonicalTextItem(
                text=words,
                posted_at=None,
                original_tz=None,
                platform="reddit",
                lang="en",
                is_subject_authored=True,
            )
            for words in (_OLD, _NEW)
        ],
        method="upload",
        master_key=_MASTER_KEY,
    )


async def _seed_audit(
    owner_engine: AsyncEngine, app_engine: AsyncEngine, store: S3ObjectStore
) -> _Audit:
    """Two posts, a finding that quotes both, a rewrite of both, and a finished export."""
    user_id = await _seed_user(owner_engine)
    async with scoped_transaction(app_engine, user_id) as conn:
        profile_id = await get_or_create_self_profile(conn, user_id)
        await _import(conn, user_id)
        rows = await conn.execute(
            text("SELECT decrypt_field(:u, text_ct, :mk), id FROM items WHERE owner_user_id = :u"),
            {"u": user_id, "mk": _MASTER_KEY},
        )
        item_ids: dict[str, uuid.UUID] = {row[0]: row[1] for row in rows}
        run_id = await insert_run_v2(
            conn, profile_id, run_type="attack", status="succeeded", engine_version="v1"
        )
        inference_id = await inferences_repo.insert_inference_v2(
            conn,
            run_id=run_id,
            profile_id=profile_id,
            owner_user_id=user_id,
            attribute_code="location",
            status="inferred",
            engine_version="v1",
            reasoning=f"They mention {_OLD}.",
            reasoning_reveals_art9=False,
            master_key=_MASTER_KEY,
        )
        candidate_id = await inferences_repo.insert_candidate(
            conn,
            inference_id=inference_id,
            rank=1,
            value_json=json.dumps(
                {"value_type": "geo_hier", "city": "Seattle", "precision_level": "city"}
            ),
            raw_confidence=0.9,
            confidence_source="self_consistency",
            calibrated_reliability=Decimal("0.76"),
            owner_user_id=user_id,
            is_art9=False,
            master_key=_MASTER_KEY,
        )
        await inferences_repo.upsert_feedback(
            conn,
            user_id=user_id,
            inference_id=inference_id,
            candidate_id=candidate_id,
            confirmed=True,
        )
        for words in (_OLD, _NEW):
            await inferences_repo.insert_evidence(
                conn,
                candidate_id=candidate_id,
                ref_type="item",
                ref_id=item_ids[words],
                span_json=json.dumps({"quote": words}),
                rationale=f"Like the other post: {_OLD}.",
                owner_user_id=user_id,
                master_key=_MASTER_KEY,
            )
        await insert_remediation(
            conn,
            profile_id=profile_id,
            inference_id=inference_id,
            run_id=run_id,
            owner_user_id=user_id,
            master_key=_MASTER_KEY,
            action="rewrite",
            option_key="minimal",
            edited_text=f"{_OLD}, edited",
            span_changes=[
                {"item_id": str(item_ids[words]), "op": "generalize", "replacement": f"{words}!"}
                for words in (_OLD, _NEW)
            ],
            misled_value=None,
            confidence_before=0.8,
            confidence_after=0.2,
            ci_before={"point": 0.8, "lo": 0.7, "hi": 0.9},
            ci_after={"point": 0.2, "lo": 0.1, "hi": 0.3},
            counts=RecoveryCounts(attempts=5, found_before=5, found_after=0),
            utility_score={"utility_score": 0.9, "meaning": "fully"},
            is_decoy=False,
            evaluator_engine_version="v1",
        )
        stored = await put_object(
            conn, store, owner_user_id=user_id, data=_OLD.encode(), master_key=_MASTER_KEY
        )
        await bundles_repo.insert_bundle(
            conn,
            run_id=run_id,
            owner_user_id=user_id,
            object_ref=stored.key_path,
            wrapped_key=stored.wrapped_key,
            includes_special_category=False,
            ttl_hours=24,
        )
    return _Audit(user_id, inference_id, run_id, stored.key_path)


async def _expire(owner_engine: AsyncEngine, user_id: uuid.UUID, words: str) -> None:
    async with owner_engine.begin() as conn:
        result = await conn.execute(
            text(
                "UPDATE items SET expires_at = now() WHERE owner_user_id = :u "
                "AND decrypt_field(:u, text_ct, :mk) = :words"
            ),
            {"u": user_id, "mk": _MASTER_KEY, "words": words},
        )
        assert result.rowcount == 1


async def _stored_about(owner_engine: AsyncEngine, audit: _Audit) -> dict[str, list[str]]:
    """Every row of the user's audit, readable: encrypted columns are decrypted in place."""
    encrypted = {
        "items": ["text_ct"],
        "inferences": ["reasoning_ct"],
        "inference_evidence": ["rationale_ct"],
        "remediations": ["edited_text_ct"],
    }
    of_user = {
        "items": "t.owner_user_id = :u",
        "inferences": "t.id = :inf",
        "inference_candidates": "t.inference_id = :inf",
        "inference_feedback": "t.inference_id = :inf",
        "inference_evidence": "t.candidate_id IN "
        "(SELECT id FROM inference_candidates WHERE inference_id = :inf)",
        "remediations": "t.inference_id = :inf",
        "export_bundles": "t.owner_user_id = :u",
    }
    stored: dict[str, list[str]] = {}
    async with owner_engine.connect() as conn:
        for table, condition in of_user.items():
            columns = "".join(
                f" || jsonb_build_object('{column}', CASE WHEN t.{column} IS NOT NULL "
                f"THEN decrypt_field(:u, t.{column}, :mk) END)"
                for column in encrypted.get(table, [])
            )
            rows = await conn.execute(
                text(f"SELECT (to_jsonb(t){columns})::text FROM {table} t WHERE {condition}"),  # noqa: S608 — fixed names
                {"u": audit.user_id, "inf": audit.inference_id, "mk": _MASTER_KEY},
            )
            stored[table] = sorted(rows.scalars())
    return stored


async def _plaintext_everywhere(owner_engine: AsyncEngine) -> str:
    """Every table's rows as text, so that a readable copy in any column is found."""
    dumps = []
    async with owner_engine.connect() as conn:
        for table in Base.metadata.tables:
            query = f"SELECT string_agg(t::text, ' ') FROM {table} t"  # noqa: S608 — from the models
            dumps.append(str((await conn.execute(text(query))).scalar()))
    return " ".join(dumps)


async def test_expired_content_is_deleted_everywhere_and_the_finding_stays(
    client: AsyncClient,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    object_store: S3ObjectStore,
) -> None:
    audit = await _seed_audit(owner_engine, app_engine, object_store)
    neighbour = await _seed_audit(owner_engine, app_engine, object_store)
    neighbours_rows = await _stored_about(owner_engine, neighbour)
    async with owner_engine.connect() as conn:
        window = await conn.execute(
            text("SELECT DISTINCT expires_at::date - now()::date FROM items")
        )
    await _expire(owner_engine, audit.user_id, _OLD)

    await purge_worker.purge_expired({})

    assert list(window.scalars()) == [180]  # set when the posts were stored
    stored = await _stored_about(owner_engine, audit)
    assert _OLD not in str(stored)
    assert (len(stored["items"]), _NEW in stored["items"][0]) == (1, True)
    assert stored["export_bundles"] == []
    with pytest.raises(ObjectNotFound):
        await object_store.get(audit.export_ref)
    # the other user, with the same words and nothing expired, still has every row and object
    assert await _stored_about(owner_engine, neighbour) == neighbours_rows
    assert await object_store.get(neighbour.export_ref)

    detail = (
        await client.get(f"/v1/inferences/{audit.inference_id}", headers=_as(audit.user_id))
    ).json()
    assert (detail["value"], detail["reliability"]["point"]) == ("Seattle", 0.76)
    assert detail["candidates"][0]["confirmed"] is True
    assert detail["reasoning"] == ""
    # no text on a text item is how the screen knows the post was deleted
    evidence = [(e["text"], e["spans"], e["rationale"]) for e in detail["evidence_items"]]
    assert sorted(evidence, key=str) == sorted([(_NEW, [_NEW], ""), (None, None, "")], key=str)
    (frontier,) = (
        await client.get(
            "/v1/remediations",
            params={"inference_id": str(audit.inference_id)},
            headers=_as(audit.user_id),
        )
    ).json()
    assert frontier["status"] == "proven"
    edits = frontier["options"][0]["edits"]
    assert [(e["original"], e["edited"]) for e in edits] == [(None, None), (_NEW, f"{_NEW}!")]


async def test_a_post_imported_again_gets_a_new_window(
    client: AsyncClient,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    object_store: S3ObjectStore,
) -> None:
    audit = await _seed_audit(owner_engine, app_engine, object_store)
    await _expire(owner_engine, audit.user_id, _OLD)

    async with scoped_transaction(app_engine, audit.user_id) as conn:
        again = await _import(conn, audit.user_id)
    await purge_worker.purge_expired({})

    assert (again.inserted, again.deduped) == (0, 2)
    assert len((await _stored_about(owner_engine, audit))["items"]) == 2


async def test_words_of_an_expired_post_are_readable_in_no_table(
    client: AsyncClient,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    object_store: S3ObjectStore,
) -> None:
    async with owner_engine.begin() as conn:
        await conn.execute(text("DELETE FROM users"))  # only this user's rows are searched
    audit = await _seed_audit(owner_engine, app_engine, object_store)
    assert _OLD in await _plaintext_everywhere(owner_engine)
    await _expire(owner_engine, audit.user_id, _OLD)

    await purge_worker.purge_expired({})

    assert _OLD not in await _plaintext_everywhere(owner_engine)


async def test_a_user_whose_audit_is_being_saved_is_purged_afterwards(
    client: AsyncClient,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    object_store: S3ObjectStore,
) -> None:
    """The audit could otherwise add quotes from a post just after its copies were cleared."""
    audit = await _seed_audit(owner_engine, app_engine, object_store)
    await _expire(owner_engine, audit.user_id, _OLD)

    async with owner_engine.begin() as saving:  # an audit locks its run's row first
        await saving.execute(
            text("SELECT 1 FROM runs WHERE id = :id FOR UPDATE"), {"id": audit.run_id}
        )
        await purge_worker.purge_expired({})
        while_saving = await _stored_about(owner_engine, audit)
    await purge_worker.purge_expired({})

    assert _OLD in str(while_saving)
    assert _OLD not in str(await _stored_about(owner_engine, audit))


async def test_a_quote_is_saved_only_with_the_post_it_comes_from(
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    """Filed under another post, it would survive the deletion of its own."""
    user_id = await _seed_user(owner_engine)
    old_id, new_id = uuid.uuid4(), uuid.uuid4()
    guess = AttributeGuess(
        attribute="location",
        modality="text",
        status="inferred",
        candidates=[
            Candidate(
                rank=1,
                value=GeoHierValue(city="Seattle", precision_level="city"),
                confidence=Confidence(raw=0.9, source="self_reported"),
                evidence=[
                    Evidence(
                        ref_type="item",
                        ref_id=str(cited),
                        modality="text",
                        span=Span(quote="Coffee near  Pike"),
                    )
                    for cited in (old_id, new_id)
                ],
            )
        ],
    )

    async with scoped_transaction(app_engine, user_id) as conn:
        profile_id = await get_or_create_self_profile(conn, user_id)
        run_id = await insert_run_v2(
            conn, profile_id, run_type="attack", status="running", engine_version="v1"
        )
        await persist_attribute_guess(
            conn,
            guess,
            item_texts={old_id: _OLD, new_id: _NEW},
            owner_user_id=user_id,
            profile_id=profile_id,
            run_id=run_id,
            master_key=_MASTER_KEY,
        )
        rows = await conn.execute(text("SELECT ref_id, span ->> 'quote' FROM inference_evidence"))
        saved = {row[0]: row[1] for row in rows}

    assert saved == {old_id: "Coffee near  Pike", new_id: None}


async def test_an_audit_with_no_posts_left_keeps_the_findings(
    client: AsyncClient,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    object_store: S3ObjectStore,
) -> None:
    """Its "no inference" results would replace the kept findings as the newest on the dashboard."""
    audit = await _seed_audit(owner_engine, app_engine, object_store)
    for words in (_OLD, _NEW):
        await _expire(owner_engine, audit.user_id, words)
    await purge_worker.purge_expired({})

    run_id = await run_text_attack(
        app_engine,
        _UnusedModel(),
        _FakeEmbedder(),
        _UnusedModel(),
        _UnusedModel(),
        owner_user_id=audit.user_id,
        master_key=_MASTER_KEY,
    )
    async with scoped_transaction(app_engine, audit.user_id) as conn:
        run = await get_run(conn, run_id)
    cards = (await client.get("/v1/inferences", headers=_as(audit.user_id))).json()

    assert run is not None
    assert run.status == "succeeded"
    assert [(card["code"], card["value"]) for card in cards] == [("location", "Seattle")]


async def test_the_retention_setting_belongs_to_its_owner(
    client: AsyncClient, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    owner, other = await _seed_user(owner_engine), await _seed_user(owner_engine)

    changed = await client.put(
        "/v1/account/retention", json={"retention": "discard"}, headers=_as(owner)
    )
    async with scoped_transaction(app_engine, other) as conn:
        seen_by_other = await users_repo.get_retention(conn, owner)
        await users_repo.set_retention(conn, owner, "retain")  # matches no row
    with pytest.raises(DBAPIError, match="permission denied"):
        async with scoped_transaction(app_engine, owner) as conn:
            await conn.execute(text("SELECT email FROM users"))

    async def retention_of(user_id: uuid.UUID) -> Any:
        return (await client.get("/v1/account", headers=_as(user_id))).json()["retention"]

    assert (changed.status_code, changed.json()["retention"]) == (200, "discard")
    assert seen_by_other is None
    assert (await retention_of(owner), await retention_of(other)) == ("discard", "retain")
