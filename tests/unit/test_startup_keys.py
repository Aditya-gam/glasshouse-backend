"""Unit: the API and the worker refuse to start without proper keys, and never print a bad one."""

from collections.abc import Iterator

import pytest

from app.core.config import get_auth_settings, get_crypto_settings, get_deleted_login_settings
from app.core.keys import InvalidKeyError
from app.main import app, lifespan
from app.workers.queue import WorkerSettings

_KEY = "0f" * 32
_CACHED = (get_auth_settings, get_crypto_settings, get_deleted_login_settings)


@pytest.fixture(autouse=True)
def _valid_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A working configuration without Clerk; explicit, so a developer's .env can't leak in."""
    monkeypatch.setenv("MASTER_KEY", _KEY)
    for name in ("CLERK_JWKS_URL", "CLERK_WEBHOOK_SECRET", "DELETED_LOGIN_HASH_KEY"):
        monkeypatch.setenv(name, "")
    for settings in _CACHED:
        settings.cache_clear()
    yield
    for settings in _CACHED:
        settings.cache_clear()


async def _start_api() -> None:
    async with lifespan(app):
        pass


async def test_both_start_with_a_valid_key() -> None:
    await _start_api()
    await WorkerSettings.on_startup({})


@pytest.mark.parametrize(
    "bad", ["", "# openssl rand -hex 32", _KEY[:-1], f"{_KEY}\n", "correct horse battery staple"]
)
async def test_neither_starts_with_a_bad_master_key(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setenv("MASTER_KEY", bad)

    for start in (_start_api(), WorkerSettings.on_startup({})):
        with pytest.raises(InvalidKeyError, match="^MASTER_KEY must be .* openssl rand") as refused:
            await start
        assert not bad or bad not in str(refused.value)


async def test_api_with_clerk_needs_the_deleted_login_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLERK_WEBHOOK_SECRET", "whsec_test")

    with pytest.raises(InvalidKeyError, match="^DELETED_LOGIN_HASH_KEY must be"):
        await _start_api()
