"""Imports endpoints — upload a platform export, then follow it (W2, write-paths D2/D3).

`POST /v1/imports` is multipart: a `platform` plus the files the adapter needs (the browser extracts
`comments.csv`/`posts.csv` or `tweets.js` and its parts before upload), or the export's zip. It
creates an `ingestion` run (202 + run_id) on the existing poll/SSE; the kept/dropped counts appear
on `ImportRead` when that run finishes.

The body is read by the handler, not declared as `UploadFile` parameters. FastAPI reads declared
form fields before it runs any dependency, and spills files over 1 MB to disk in plaintext; here
nothing is read until the caller has consent, and nothing is ever written to disk.
"""

import asyncio
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Annotated, Any, cast
from uuid import UUID

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from python_multipart.exceptions import FormParserError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.api.deps import (
    get_app_engine,
    get_arq_pool,
    get_current_user,
    get_master_key,
    get_object_store,
    get_owner_engine,
    get_scoped_session,
)
from app.api.errors import (
    DomainError,
    NotFound,
    PayloadTooLarge,
    UnprocessableUpload,
    UploadsBusy,
)
from app.api.v1.pagination import InvalidCursor, decode_cursor, encode_cursor
from app.api.v1.schemas import ImportPage, ImportRead, Problem, RunAccepted
from app.core.config import ImportSettings, get_import_settings
from app.ingestion.bundle import UnusableUpload, UploadPlatform, UploadTooLarge, build_bundle
from app.repositories import import_sources as import_sources_repo
from app.services import imports as imports_service
from app.storage.base import ObjectStore

router = APIRouter(prefix="/v1/imports", tags=["imports"])

_MAX_FILES = 100
_READ_TIMEOUT_SECONDS = 600
_IDLE_TIMEOUT_SECONDS = 30  # a client that stopped sending must not keep its upload slot
_MULTIPART_OVERHEAD_BYTES = 64 * 1024  # boundaries and part headers, on top of the files
_TOO_LARGE = "The upload is over the size limit."
_NOT_A_FORM = "Send multipart/form-data with a `platform` of `reddit` or `x` and at least one file."

_UPLOAD_FORM = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["platform", "files"],
                    "properties": {
                        "platform": {
                            "type": "string",
                            "enum": ["reddit", "x"],
                            "title": "Platform",
                        },
                        "files": {
                            "type": "array",
                            "title": "Files",
                            "items": {
                                "type": "string",
                                "contentMediaType": "application/octet-stream",
                            },
                        },
                    },
                }
            }
        },
    }
}


_PROBLEM: dict[str, Any] = {"model": Problem, "content": {"application/problem+json": {}}}
_UPLOAD_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_403_FORBIDDEN: _PROBLEM,
    status.HTTP_413_CONTENT_TOO_LARGE: _PROBLEM,
    status.HTTP_503_SERVICE_UNAVAILABLE: _PROBLEM,
}


class _UploadSlots:
    """Bounds the memory that uploads can hold: a few at once, and one per user, so that nobody can
    take every slot."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._users: set[UUID] = set()

    @contextmanager
    def hold(self, user_id: UUID) -> Iterator[None]:
        if user_id in self._users or len(self._users) >= self._limit:
            raise UploadsBusy("Try again in a few seconds.")
        self._users.add(user_id)
        try:
            yield
        finally:
            self._users.discard(user_id)


@lru_cache(maxsize=1)
def _upload_slots() -> _UploadSlots:
    """The process-wide slots."""
    return _UploadSlots(get_import_settings().max_concurrent)


class _InMemoryFormParser(MultiPartParser):
    spool_max_size = 0  # SpooledTemporaryFile: never roll over to disk


async def _capped(request: Request, max_bytes: int) -> AsyncGenerator[bytes, None]:
    received = 0
    stream = request.stream()
    while (chunk := await asyncio.wait_for(anext(stream, None), _IDLE_TIMEOUT_SECONDS)) is not None:
        received += len(chunk)
        if received > max_bytes:
            raise PayloadTooLarge(_TOO_LARGE)
        yield chunk


async def _read_upload(
    request: Request, *, max_bytes: int
) -> tuple[UploadPlatform, list[tuple[str, bytes]]]:
    """The form's platform and files, held in memory; refused as soon as it exceeds the cap."""
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise UnprocessableUpload(_NOT_A_FORM)
    body_limit = max_bytes + _MULTIPART_OVERHEAD_BYTES
    # Only a shortcut for honest clients; `_capped` counts what actually arrives.
    declared = request.headers.get("content-length", "")
    if declared.isdecimal() and int(declared) > body_limit:
        raise PayloadTooLarge(_TOO_LARGE)
    parser = _InMemoryFormParser(
        request.headers, _capped(request, body_limit), max_files=_MAX_FILES, max_fields=1
    )
    try:
        async with asyncio.timeout(_READ_TIMEOUT_SECONDS):
            form = await parser.parse()
    except (MultiPartException, FormParserError, UnicodeError) as exc:
        raise UnprocessableUpload(_NOT_A_FORM) from exc
    except TimeoutError as exc:
        raise DomainError("The upload took too long.") from exc
    try:
        platform = form.get("platform")
        files = [file for file in form.getlist("files") if isinstance(file, UploadFile)]
        if platform not in ("reddit", "x") or not files:
            raise UnprocessableUpload(_NOT_A_FORM)
        if sum(file.size or 0 for file in files) > max_bytes:
            raise PayloadTooLarge(_TOO_LARGE)
        uploads = [(file.filename or "", await file.read()) for file in files]
    finally:
        await form.close()
    return cast(UploadPlatform, platform), uploads


async def _receive_bundle(request: Request, limits: ImportSettings) -> tuple[UploadPlatform, bytes]:
    """Read the upload and reduce it to the bundle; the raw files are released on return."""
    platform, uploads = await _read_upload(request, max_bytes=limits.max_upload_bytes)
    try:
        bundle = await asyncio.to_thread(
            build_bundle,
            platform,
            uploads,
            max_members=limits.max_members,
            max_uncompressed_bytes=limits.max_uncompressed_bytes,
        )
    except UploadTooLarge as exc:
        raise PayloadTooLarge(str(exc)) from exc
    except UnusableUpload as exc:
        raise UnprocessableUpload(str(exc)) from exc
    return platform, bundle


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra=_UPLOAD_FORM,
    responses=_UPLOAD_RESPONSES,
)
async def create_import(
    request: Request,
    user_id: Annotated[UUID, Depends(get_current_user)],
    engine: Annotated[AsyncEngine, Depends(get_app_engine)],
    owner_engine: Annotated[AsyncEngine, Depends(get_owner_engine)],
    store: Annotated[ObjectStore, Depends(get_object_store)],
    pool: Annotated[ArqRedis, Depends(get_arq_pool)],
    master_key: Annotated[str, Depends(get_master_key)],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> RunAccepted:
    """Upload an export → an ingestion run (202 + run_id).

    Send the extracted files or the export's zip. 403 without `self_audit` consent, 413 over the
    size limit, 503 with `Retry-After` when too many uploads are in progress. A repeated
    `Idempotency-Key` returns the original run without storing or processing the upload again.
    """
    accepted = await imports_service.check_upload(
        engine, user_id=user_id, idempotency_key=idempotency_key
    )
    if accepted is None:
        with _upload_slots().hold(user_id):
            platform, bundle = await _receive_bundle(request, get_import_settings())
            accepted = await imports_service.stage_upload(
                engine,
                owner_engine,
                store,
                user_id=user_id,
                platform=platform,
                bundle=bundle,
                idempotency_key=idempotency_key,
                master_key=master_key,
            )
    if accepted.created:
        run_id = accepted.run_id
        try:
            # Ids only. `stage_upload` has committed, so the worker is sure to find the run.
            await pool.enqueue_job(
                "ingestion_run", str(run_id), str(user_id), _job_id=f"ingestion:{run_id}"
            )
        except Exception as exc:  # no job will ever pick it up: don't leave the upload behind
            await imports_service.abandon_upload(engine, store, user_id=user_id, run_id=run_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="queue unavailable"
            ) from exc
    return RunAccepted(run_id=accepted.run_id, status=accepted.status)


def _to_import_read(row: import_sources_repo.ImportRow) -> ImportRead:
    return ImportRead(
        id=row.id,
        platform=row.platform,
        status=row.status,
        run_id=row.run_id,
        kept_count=row.kept_count,
        dropped_count=row.dropped_count,
        created_at=row.created_at,
    )


@router.get("")
async def list_imports(
    conn: Annotated[AsyncConnection, Depends(get_scoped_session)],
    user_id: Annotated[UUID, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> ImportPage:
    """The caller's imports, newest first, cursor-paginated like `GET /v1/runs`.

    `cursor` is an opaque token from a prior page's `next_cursor`; a malformed one is a 422.
    """
    try:
        after = decode_cursor(cursor) if cursor else None
    except InvalidCursor as exc:
        raise RequestValidationError(
            [{"loc": ("query", "cursor"), "msg": str(exc), "type": "value_error"}]
        ) from exc
    rows, next_key = await import_sources_repo.list_imports_page(
        conn, user_id=user_id, limit=limit, after=after
    )
    return ImportPage(
        items=[_to_import_read(row) for row in rows],
        next_cursor=encode_cursor(*next_key) if next_key is not None else None,
    )


@router.get("/{import_id}")
async def get_import(
    import_id: UUID,
    conn: Annotated[AsyncConnection, Depends(get_scoped_session)],
    user_id: Annotated[UUID, Depends(get_current_user)],
) -> ImportRead:
    """One import with its run's status; 404 if absent or another user's."""
    row = await import_sources_repo.get_import(conn, import_id, user_id=user_id)
    if row is None:
        raise NotFound("import not found")
    return _to_import_read(row)
