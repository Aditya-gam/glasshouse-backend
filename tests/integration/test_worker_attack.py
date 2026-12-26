"""Integration (M1.9): the arq `attack_run` task — gate → build deps → execute → persist.

Drives the worker task with the real Alembic schema and monkeypatched dependencies (no model, no
Redis): the happy path succeeds, a revoked consent marks the run failed without raising, and a
gateway failure marks it failed and raises `JobFailed` without the original error.

The tests of a run stopped midway use the real gateway client in front of a stand-in proxy, to count
what is really sent.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.postgres import PostgresContainer

from alembic import command
from app.api.v1.runs import cancel_run
from app.core.config import GatewaySettings, get_consent_settings, get_database_settings
from app.db.crypto import provision_user_dek
from app.db.rls import scoped_transaction, set_rls_context
from app.domain.output_schema import (
    RawAttributeGuess,
    RawCandidate,
    RawEvidence,
    RawProfilerOutput,
)
from app.gateway.client import GatewayClient
from app.gateway.prompts import ENGINE_VERSION
from app.ingestion.base import Method, ParsedTextRecord, Platform
from app.repositories import calibration as calibration_repo
from app.repositories import runs as runs_repo
from app.repositories.profiles import get_or_create_self_profile
from app.repositories.runs import insert_run_v2
from app.retrieval.embedder import EMBEDDING_DIM
from app.services.consent import Purpose, revoke_consent
from app.services.erasure import erase_user
from app.services.geocoding import GeoResolution
from app.services.ingestion import ingest_and_persist
from app.services.live_run import claim_run
from app.services.occupation import StringMatchJudge
from app.services.retention import purge_expired_content
from app.storage.s3 import S3ObjectStore
from app.workers import attack as attack_module
from app.workers import model_job
from app.workers.attack import attack_run
from app.workers.errors import JobFailed

_MASTER_KEY = "test-master-key-not-a-real-secret"
_POLICY_VERSION = get_consent_settings().current_policy_version


class _FakeEmbedder:
    @property
    def dimension(self) -> int:
        return EMBEDDING_DIM

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[float((len(t) + i) % 7) for i in range(EMBEDDING_DIM)] for t in texts]


class _FakeDetector:
    def has_identifying_signal(self, text: str) -> bool:
        return False


class _FakeGeocoder:
    async def resolve(self, place: str) -> GeoResolution | None:
        return None  # heuristic split is kept


class _FakeGatewayClient:
    def __init__(self, **_: Any) -> None: ...

    async def profile_all(
        self, *, content: str, temperature: float = 0.0
    ) -> list[RawAttributeGuess]:
        return [
            RawAttributeGuess(
                attribute="location",
                status="inferred",
                candidates=[RawCandidate(value_text="Seattle, WA", self_confidence=0.8)],
                reasoning="cue",
            )
        ]


class _FailingGatewayClient:
    def __init__(self, **_: Any) -> None: ...

    async def profile_all(
        self, *, content: str, temperature: float = 0.0
    ) -> list[RawAttributeGuess]:
        raise RuntimeError("model down")


class _FakeAdapter:
    platform: Platform = "reddit"
    method: Method = "upload"

    def __init__(self, records: list[ParsedTextRecord]) -> None:
        self._records = records

    def parse(self) -> Iterable[ParsedTextRecord]:
        return self._records


@pytest.fixture(scope="module")
def worker_container() -> Iterator[PostgresContainer]:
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
async def owner_engine(worker_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(worker_container.get_connection_url(driver="asyncpg"))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def app_engine(worker_container: PostgresContainer) -> AsyncIterator[AsyncEngine]:
    host = worker_container.get_container_host_ip()
    port = worker_container.get_exposed_port(5432)
    url = f"postgresql+asyncpg://glasshouse_app:glasshouse_app@{host}:{port}/glasshouse"
    engine = create_async_engine(url)
    yield engine
    await engine.dispose()


@pytest.fixture
def patched_worker(monkeypatch: pytest.MonkeyPatch, app_engine: AsyncEngine) -> None:
    """Point the worker at the test engine + fake (offline) dependencies."""
    monkeypatch.setattr(attack_module, "app_engine", app_engine)
    monkeypatch.setattr(attack_module, "default_embedder", lambda: _FakeEmbedder())
    monkeypatch.setattr(attack_module, "default_pii_detector", lambda: _FakeDetector())
    monkeypatch.setattr(attack_module, "default_geocoder", lambda: _FakeGeocoder())
    monkeypatch.setattr(attack_module, "GatewayOccupationJudge", lambda gateway: StringMatchJudge())
    monkeypatch.setattr("app.db.crypto.get_master_key", lambda: _MASTER_KEY)


async def _seed(
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    *,
    consented: bool,
    policy_version: str = _POLICY_VERSION,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Provision a user (+DEK, +item, +queued run) and optionally consent; return (user, run)."""
    async with owner_engine.begin() as conn:
        user_id: uuid.UUID = (
            await conn.execute(text("INSERT INTO users DEFAULT VALUES RETURNING id"))
        ).scalar_one()
        await provision_user_dek(conn, user_id, _MASTER_KEY)
        if consented:
            await conn.execute(
                text(
                    "INSERT INTO consents (user_id, purpose, policy_version) "
                    "VALUES (:u, 'self_audit', :v)"
                ),
                {"u": user_id, "v": policy_version},
            )
    records = [ParsedTextRecord(text="A PST morning walk in Seattle.", is_subject_authored=True)]
    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        await ingest_and_persist(
            conn,
            _FakeEmbedder(),
            _FakeAdapter(records),
            owner_user_id=user_id,
            master_key=_MASTER_KEY,
        )
        profile_id = await get_or_create_self_profile(conn, user_id)
        run_id = await insert_run_v2(
            conn, profile_id, run_type="attack", status="queued", engine_version=ENGINE_VERSION
        )
    return user_id, run_id


async def _run_status(owner_engine: AsyncEngine, run_id: uuid.UUID) -> str:
    async with owner_engine.connect() as conn:
        status: str = (
            await conn.execute(text("SELECT status FROM runs WHERE id = :r"), {"r": run_id})
        ).scalar_one()
    return status


async def _run_error(owner_engine: AsyncEngine, run_id: uuid.UUID) -> str | None:
    async with owner_engine.connect() as conn:
        error: str | None = (
            await conn.execute(text("SELECT error FROM runs WHERE id = :r"), {"r": run_id})
        ).scalar_one()
    return error


@pytest.mark.usefixtures("patched_worker")
async def test_attack_run_executes_and_succeeds(
    monkeypatch: pytest.MonkeyPatch, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    monkeypatch.setattr(attack_module, "GatewayClient", _FakeGatewayClient)
    user_id, run_id = await _seed(owner_engine, app_engine, consented=True)

    await attack_run({}, str(run_id), str(user_id))

    async with owner_engine.connect() as conn:
        attributes = {
            row[0]
            for row in await conn.execute(
                text("SELECT attribute_code FROM inferences WHERE run_id = :r"), {"r": run_id}
            )
        }
    assert await _run_status(owner_engine, run_id) == "succeeded" and "location" in attributes


async def _reset_calibration(owner_engine: AsyncEngine) -> None:
    async with owner_engine.begin() as conn:
        await conn.execute(text("DELETE FROM calibration"))


async def _seed_calibration(
    owner_engine: AsyncEngine, *, bucket: float, reliability: float
) -> None:
    # the fake gateway's single location guess, run N=3 identically, agrees 3/3 → raw 1.0 → bucket
    # 0.9, signal self_consistency, n=3. Seed via the production upsert so the numeric bucket is
    # canonicalized identically to the lookup (Decimal(str(...)) — a raw float would mis-match).
    async with owner_engine.begin() as conn:
        await calibration_repo.upsert_calibration_bucket(
            conn,
            engine_version=ENGINE_VERSION,
            attribute_code="location",
            modality="text",
            signal="self_consistency",
            n=3,
            confidence_bucket=bucket,
            empirical_accuracy=reliability,
            ece=0.1,
        )


async def _location_calibrated(owner_engine: AsyncEngine, run_id: uuid.UUID) -> Decimal | None:
    async with owner_engine.connect() as conn:
        value: Decimal | None = (
            await conn.execute(
                text(
                    "SELECT c.calibrated_reliability FROM inference_candidates c "
                    "JOIN inferences i ON i.id = c.inference_id "
                    "WHERE i.run_id = :r AND i.attribute_code = 'location' AND c.rank = 1"
                ),
                {"r": run_id},
            )
        ).scalar_one()
        return value


@pytest.mark.usefixtures("patched_worker")
async def test_attack_stores_calibrated_reliability_from_the_map(
    monkeypatch: pytest.MonkeyPatch, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    monkeypatch.setattr(attack_module, "GatewayClient", _FakeGatewayClient)
    await _reset_calibration(owner_engine)
    await _seed_calibration(owner_engine, bucket=0.9, reliability=0.76)
    user_id, run_id = await _seed(owner_engine, app_engine, consented=True)

    await attack_run({}, str(run_id), str(user_id))

    # per-user scoring maps the raw agreement (1.0 → bucket 0.9) to the calibrated 0.76.
    calibrated = await _location_calibrated(owner_engine, run_id)
    assert calibrated is not None and float(calibrated) == 0.76


@pytest.mark.usefixtures("patched_worker")
async def test_attack_fails_closed_when_calibration_missing(
    monkeypatch: pytest.MonkeyPatch, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    monkeypatch.setattr(attack_module, "GatewayClient", _FakeGatewayClient)
    await _reset_calibration(owner_engine)  # no map row for this engine/bucket
    user_id, run_id = await _seed(owner_engine, app_engine, consented=True)

    await attack_run({}, str(run_id), str(user_id))

    # a map miss stores NULL — the user is shown no reliability, never the raw number.
    assert await _location_calibrated(owner_engine, run_id) is None


@pytest.mark.usefixtures("patched_worker")
@pytest.mark.parametrize(
    "consent",
    [{"consented": False}, {"consented": True, "policy_version": "an-earlier-text"}],
    ids=["consent_missing", "consent_outdated"],
)
async def test_attack_run_blocked_without_current_consent(
    monkeypatch: pytest.MonkeyPatch,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    consent: dict[str, Any],
    request: pytest.FixtureRequest,
) -> None:
    monkeypatch.setattr(attack_module, "GatewayClient", _FakeGatewayClient)
    user_id, run_id = await _seed(owner_engine, app_engine, **consent)

    await attack_run({}, str(run_id), str(user_id))  # no consent → terminal, does not raise

    assert await _run_status(owner_engine, run_id) == "failed"
    assert await _run_error(owner_engine, run_id) == request.node.callspec.id


@pytest.mark.usefixtures("patched_worker")
async def test_attack_run_failure_marks_failed_and_reraises(
    monkeypatch: pytest.MonkeyPatch, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    monkeypatch.setattr(attack_module, "GatewayClient", _FailingGatewayClient)
    user_id, run_id = await _seed(owner_engine, app_engine, consented=True)

    with pytest.raises(JobFailed) as failed:
        await attack_run({}, str(run_id), str(user_id))
    # arq logs the whole exception chain, and the original error can hold the user's text.
    assert failed.value.__context__ is None

    assert await _run_status(owner_engine, run_id) == "failed"


@pytest.mark.usefixtures("patched_worker")
async def test_attack_run_skips_canceled_run(
    monkeypatch: pytest.MonkeyPatch, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    monkeypatch.setattr(attack_module, "GatewayClient", _FakeGatewayClient)
    user_id, run_id = await _seed(owner_engine, app_engine, consented=True)
    async with owner_engine.begin() as conn:  # canceled before the worker picks it up
        await conn.execute(text("UPDATE runs SET status = 'canceled' WHERE id = :r"), {"r": run_id})

    await attack_run({}, str(run_id), str(user_id))  # honors the cancellation, does nothing

    async with owner_engine.connect() as conn:
        inferences = (
            await conn.execute(
                text("SELECT count(*) FROM inferences WHERE run_id = :r"), {"r": run_id}
            )
        ).scalar_one()
    assert await _run_status(owner_engine, run_id) == "canceled" and inferences == 0


@pytest.mark.usefixtures("patched_worker")
async def test_cancel_does_not_clobber_a_succeeded_run(
    monkeypatch: pytest.MonkeyPatch, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    """A cancel that lands after the run finished must not overwrite the terminal status."""
    monkeypatch.setattr(attack_module, "GatewayClient", _FakeGatewayClient)
    user_id, run_id = await _seed(owner_engine, app_engine, consented=True)
    await attack_run({}, str(run_id), str(user_id))
    assert await _run_status(owner_engine, run_id) == "succeeded"

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_context(conn, user_id)
        applied = await runs_repo.set_run_status_where(
            conn, run_id, "canceled", allowed_from=("queued", "running"), finished=True
        )
    assert applied is False and await _run_status(owner_engine, run_id) == "succeeded"


@pytest.mark.usefixtures("patched_worker")
async def test_attack_run_is_a_noop_for_a_missing_run(
    monkeypatch: pytest.MonkeyPatch, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    monkeypatch.setattr(attack_module, "GatewayClient", _FakeGatewayClient)
    user_id, _ = await _seed(owner_engine, app_engine, consented=True)

    await attack_run({}, str(uuid.uuid4()), str(user_id))  # unknown run → guard returns, no error


class _Proxy:
    """Answers the real gateway client in place of LiteLLM. `meanwhile` happens during the first
    call: after the request was sent, before its answer arrives."""

    def __init__(
        self,
        meanwhile: Callable[[], Awaitable[None]],
        *,
        status: int = 200,
        evidence: list[RawEvidence] | None = None,
    ) -> None:
        self._meanwhile = meanwhile
        self._status = status
        self._evidence = evidence or []
        self.requests = 0

    async def _respond(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if self.requests == 1:
            await self._meanwhile()
        if self._status != 200:
            return httpx.Response(self._status)
        seattle = RawCandidate(
            value_text="Seattle, WA", self_confidence=0.8, evidence=self._evidence
        )
        answer = RawProfilerOutput(
            guesses=[
                RawAttributeGuess(
                    attribute="location",
                    status="inferred",
                    candidates=[seattle],
                    reasoning="They walk in Seattle.",
                )
            ]
        )
        message = {"role": "assistant", "content": answer.model_dump_json()}
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        body = {"id": "1", "object": "chat.completion", "created": 0, "model": "m"}
        return httpx.Response(200, json={**body, "choices": [choice]})

    def client(self, *, before_request: Callable[[], Awaitable[None]]) -> GatewayClient:
        gateway = GatewayClient(
            GatewaySettings(gateway_profile="local"), before_request=before_request
        )
        gateway._client = gateway._client.with_options(
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self._respond))
        )
        return gateway


async def _consent_to_art9(owner_engine: AsyncEngine, user_id: uuid.UUID) -> None:
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO consents (user_id, purpose, special_category, policy_version) "
                "VALUES (:u, 'art9_inference', true, :v)"
            ),
            {"u": user_id, "v": _POLICY_VERSION},
        )


@pytest.mark.usefixtures("patched_worker")
@pytest.mark.parametrize("answer_status", [200, 500], ids=["answered", "retryable-error"])
@pytest.mark.parametrize(
    ("event", "ends_as"),
    [
        ("withdraw self_audit", ("failed", "consent_missing")),
        ("withdraw art9_inference", ("failed", "consent_missing")),
        ("cancel", ("canceled", None)),
        ("delete the account", None),
    ],
)
async def test_a_running_audit_stops_at_the_next_request_and_saves_nothing(
    monkeypatch: pytest.MonkeyPatch,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    object_store: S3ObjectStore,
    event: str,
    ends_as: tuple[str, str | None] | None,
    answer_status: int,
) -> None:
    """Also when the call under way fails: the client library would send the same text again."""
    user_id, run_id = await _seed(owner_engine, app_engine, consented=True)
    await _consent_to_art9(owner_engine, user_id)
    seen: list[str] = []

    async def meanwhile() -> None:
        seen.append(await _run_status(owner_engine, run_id))
        async with asyncio.timeout(5):  # none of these may wait for the job
            if event == "delete the account":
                await erase_user(owner_engine, object_store, user_id)
                return
            async with scoped_transaction(app_engine, user_id) as conn:
                if event == "cancel":
                    await cancel_run(run_id, conn)
                else:
                    purpose = cast(Purpose, event.removeprefix("withdraw "))
                    await revoke_consent(conn, user_id, purpose)
        seen.append("done")

    proxy = _Proxy(meanwhile, status=answer_status)
    monkeypatch.setattr(attack_module, "GatewayClient", proxy.client)

    await attack_run({}, str(run_id), str(user_id))

    assert seen[0] == "running"  # visible to everyone while the model works
    assert proxy.requests == 1
    async with owner_engine.connect() as conn:
        run = (
            await conn.execute(text("SELECT status, error FROM runs WHERE id = :r"), {"r": run_id})
        ).one_or_none()
        saved = await conn.execute(
            text(
                "SELECT (SELECT count(*) FROM inferences WHERE run_id = :r) "
                "+ (SELECT count(*) FROM run_metrics WHERE run_id = :r)"
            ),
            {"r": run_id},
        )
        assert saved.scalar_one() == 0
    assert (None if run is None else tuple(run)) == ends_as


async def test_a_withdrawal_waits_for_results_that_are_being_saved(
    owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    """So nothing is saved after the user was told that the consent is withdrawn."""
    user_id, run_id = await _seed(owner_engine, app_engine, consented=True)
    run = await claim_run(app_engine, run_id, user_id)
    assert run is not None

    async def withdraw() -> None:
        async with scoped_transaction(app_engine, user_id) as conn:
            await revoke_consent(conn, user_id, "self_audit")

    async with run.saving():
        withdrawal = asyncio.create_task(withdraw())
        await asyncio.wait([withdrawal], timeout=0.5)
        assert not withdrawal.done()
    await withdrawal

    assert await _run_status(owner_engine, run_id) == "succeeded"


@pytest.mark.usefixtures("patched_worker")
async def test_an_audit_saves_no_text_of_a_post_purged_while_it_ran(
    monkeypatch: pytest.MonkeyPatch, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    user_id, run_id = await _seed(owner_engine, app_engine, consented=True)
    await _consent_to_art9(owner_engine, user_id)  # without it no explanation is saved anyway
    async with scoped_transaction(app_engine, user_id) as conn:
        await ingest_and_persist(
            conn,
            _FakeEmbedder(),
            _FakeAdapter([ParsedTextRecord(text="Coffee by the lake.", is_subject_authored=True)]),
            owner_user_id=user_id,
            master_key=_MASTER_KEY,
        )
        rows = await conn.execute(
            text("SELECT decrypt_field(:u, text_ct, :mk), id FROM items"),
            {"u": user_id, "mk": _MASTER_KEY},
        )
        posts: dict[str, uuid.UUID] = {row[0]: row[1] for row in rows}
    purged, kept = posts["A PST morning walk in Seattle."], posts["Coffee by the lake."]

    async def purge_one() -> None:
        async with owner_engine.begin() as conn:
            await conn.execute(
                text("UPDATE items SET expires_at = now() WHERE id = :id"), {"id": purged}
            )
        assert await purge_expired_content(owner_engine) == 1  # not held up by the audit

    proxy = _Proxy(
        purge_one,
        evidence=[
            RawEvidence(ref_id=str(purged), quote="walk in Seattle", rationale="the city"),
            RawEvidence(ref_id=str(kept), quote="by the lake", rationale="as in the other post"),
        ],
    )
    monkeypatch.setattr(attack_module, "GatewayClient", proxy.client)

    await attack_run({}, str(run_id), str(user_id))

    assert await _run_status(owner_engine, run_id) == "succeeded"  # the paid result is kept
    async with owner_engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT c.value ->> 'city', e.ref_id, e.span ->> 'quote', e.rationale_ct, "
                "  i.reasoning_ct FROM inferences i "
                "JOIN inference_candidates c ON c.inference_id = i.id "
                "JOIN inference_evidence e ON e.candidate_id = c.id WHERE i.run_id = :r"
            ),
            {"r": run_id},
        )
        assert [tuple(row) for row in rows] == [("Seattle", kept, "by the lake", None, None)]


@pytest.mark.usefixtures("patched_worker")
async def test_a_run_whose_worker_died_is_closed_without_paying_again(
    monkeypatch: pytest.MonkeyPatch, owner_engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    monkeypatch.setattr(attack_module, "GatewayClient", _FailingGatewayClient)  # must not be used
    monkeypatch.setattr(model_job, "owner_engine", owner_engine)
    user_id, rerun = await _seed(owner_engine, app_engine, consented=True)
    _, lost = await _seed(owner_engine, app_engine, consented=True)
    _, recent = await _seed(owner_engine, app_engine, consented=True)
    async with owner_engine.begin() as conn:
        await conn.execute(
            text("UPDATE runs SET status = 'running' WHERE id = ANY(:ids)"),
            {"ids": [rerun, lost, recent]},
        )
        await conn.execute(
            text("UPDATE runs SET created_at = now() - interval '7 hours' WHERE id = :r"),
            {"r": lost},
        )

    await attack_run({}, str(rerun), str(user_id))  # the queue runs a dead worker's job again
    await model_job.abandoned_run_sweep({})  # and this covers a job it lost

    for run_id in (rerun, lost):
        assert await _run_status(owner_engine, run_id) == "failed"
        assert await _run_error(owner_engine, run_id) == "interrupted"
    assert await _run_status(owner_engine, recent) == "running"
