"""RFC 9457 problem+json error model (error-model.md).

Typed domain exceptions are transport-agnostic; one set of handlers maps them — and FastAPI's
HTTPException / validation errors — to ``application/problem+json``. Never leak stack traces or
internals. Fail closed: ownership failures surface as 404 (no IDOR existence signal).
"""

from typing import Any, cast

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.services.consent import (
    ConsentOutdatedError,
    ConsentRequiredError,
    DecoyNotConfirmedError,
    StalePolicyVersionError,
)
from app.services.erasure import ErasureBusyError

_PROBLEM_BASE = "https://glasshouse.app/problems"
_MEDIA_TYPE = "application/problem+json"


class DomainError(Exception):
    """Base for transport-agnostic domain failures; mapped to problem+json at the edge."""

    status_code: int = status.HTTP_400_BAD_REQUEST
    problem_type: str = "about:blank"
    title: str = "Request failed"
    retry_after_seconds: int | None = None

    def __init__(self, detail: str | None = None) -> None:
        self.detail = detail
        super().__init__(detail or self.title)


class NotFound(DomainError):
    """Also used for ownership failures — hide existence rather than signal an IDOR target."""

    status_code = status.HTTP_404_NOT_FOUND
    problem_type = f"{_PROBLEM_BASE}/not-found"
    title = "Not found"


class PayloadTooLarge(DomainError):
    """An upload is over a size or member limit."""

    status_code = status.HTTP_413_CONTENT_TOO_LARGE
    problem_type = f"{_PROBLEM_BASE}/payload-too-large"
    title = "Upload too large"


class UploadsBusy(DomainError):
    """This process is already holding as many uploads as it may; the client should retry."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    problem_type = f"{_PROBLEM_BASE}/uploads-busy"
    title = "Too many uploads in progress"
    retry_after_seconds = 10


class UnprocessableUpload(DomainError):
    """An upload is well-formed HTTP but not an export we can read."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    problem_type = f"{_PROBLEM_BASE}/unprocessable-upload"
    title = "Upload not readable"


class NotImplementedYet(DomainError):
    """A contract-first stub: the endpoint's engine milestone has not landed yet."""

    status_code = status.HTTP_501_NOT_IMPLEMENTED
    problem_type = f"{_PROBLEM_BASE}/not-implemented"
    title = "Not implemented yet"


def _problem(
    *, status_code: int, title: str, problem_type: str, detail: str | None, instance: str
) -> JSONResponse:
    body: dict[str, Any] = {"type": problem_type, "title": title, "status": status_code}
    if detail:
        body["detail"] = detail
    body["instance"] = instance
    return JSONResponse(status_code=status_code, content=body, media_type=_MEDIA_TYPE)


async def _domain_handler(request: Request, exc: Exception) -> JSONResponse:
    err = cast(DomainError, exc)
    response = _problem(
        status_code=err.status_code,
        title=err.title,
        problem_type=err.problem_type,
        detail=err.detail,
        instance=request.url.path,
    )
    if err.retry_after_seconds is not None:
        response.headers["Retry-After"] = str(err.retry_after_seconds)
    return response


async def _http_handler(request: Request, exc: Exception) -> JSONResponse:
    err = cast(StarletteHTTPException, exc)
    return _problem(
        status_code=err.status_code,
        title=str(err.detail) if err.detail else "Error",
        problem_type="about:blank",
        detail=None,
        instance=request.url.path,
    )


async def _validation_handler(request: Request, exc: Exception) -> JSONResponse:
    return _problem(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        title="Validation error",
        problem_type=f"{_PROBLEM_BASE}/validation",
        detail="The request did not match the schema.",
        instance=request.url.path,
    )


async def _consent_handler(request: Request, exc: Exception) -> JSONResponse:
    """The consent gate (services/consent.py) denied the run → 403 (fail closed).

    Two problem types, so a client can tell a first consent from one to agree to again because the
    policy text changed.
    """
    outdated = isinstance(exc, ConsentOutdatedError)
    return _problem(
        status_code=status.HTTP_403_FORBIDDEN,
        title="Consent out of date" if outdated else "Consent required",
        problem_type=f"{_PROBLEM_BASE}/{'consent-outdated' if outdated else 'consent-missing'}",
        detail=str(exc),  # the purpose only — never PII
        instance=request.url.path,
    )


async def _decoy_handler(request: Request, exc: Exception) -> JSONResponse:
    """A decoy edit was requested without the per-use confirm → 403 (fail closed; never auto-inject)."""  # noqa: E501
    return _problem(
        status_code=status.HTTP_403_FORBIDDEN,
        title="Decoy confirmation required",
        problem_type=f"{_PROBLEM_BASE}/decoy-unconfirmed",
        detail=str(exc),  # a fixed message — never PII
        instance=request.url.path,
    )


async def _stale_policy_handler(request: Request, exc: Exception) -> JSONResponse:
    """A grant cited a policy version that is not the current one → 409 (nothing recorded)."""
    return _problem(
        status_code=status.HTTP_409_CONFLICT,
        title="Stale policy version",
        problem_type=f"{_PROBLEM_BASE}/consent-version-stale",
        detail=str(exc),  # a fixed message — never the submitted value
        instance=request.url.path,
    )


async def _erasure_busy_handler(request: Request, exc: Exception) -> JSONResponse:
    """A job of the user's is still running, so nothing was erased → 503; retry the call."""
    return _problem(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        title="Account is in use",
        problem_type=f"{_PROBLEM_BASE}/erasure-busy",
        detail=str(exc),  # a fixed message
        instance=request.url.path,
    )


def register_error_handlers(app: FastAPI) -> None:
    """Wire the problem+json handlers onto the app."""
    app.add_exception_handler(DomainError, _domain_handler)
    app.add_exception_handler(ConsentRequiredError, _consent_handler)
    app.add_exception_handler(DecoyNotConfirmedError, _decoy_handler)
    app.add_exception_handler(StalePolicyVersionError, _stale_policy_handler)
    app.add_exception_handler(ErasureBusyError, _erasure_busy_handler)
    app.add_exception_handler(StarletteHTTPException, _http_handler)
    app.add_exception_handler(RequestValidationError, _validation_handler)
