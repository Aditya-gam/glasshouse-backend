"""Unit: the app does not start with a broken separation chain or with a provider key in reach."""

from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.core.config import ForbiddenKeySettings, get_gateway_settings
from app.gateway.slots import _SLOT_MODELS, ProviderKeyLeakError, SeparationError
from app.main import app
from app.workers.queue import WorkerSettings

_ROOT = Path(__file__).parents[2]


async def _start_api() -> None:
    async with app.router.lifespan_context(app):
        pass


async def _start_worker() -> None:
    await WorkerSettings.on_startup({})


Start = Callable[[], Awaitable[None]]
both_processes = pytest.mark.parametrize("start", [_start_api, _start_worker])


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """No keys from the developer's own shell or `.env`; settings are read again in each test."""
    monkeypatch.chdir(tmp_path)
    for name in ForbiddenKeySettings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("LITELLM_VIRTUAL_KEY", "sk-virtual")
    monkeypatch.setenv("GATEWAY_PROFILE", "claude")
    get_gateway_settings.cache_clear()
    yield
    get_gateway_settings.cache_clear()


@both_processes
@pytest.mark.parametrize("profile", ["local", "claude"])
async def test_starts_with_a_shipped_profile(
    start: Start, profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GATEWAY_PROFILE", profile)
    await start()


@both_processes
async def test_refuses_to_start_when_two_slots_share_a_model(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude = _SLOT_MODELS["claude"]
    monkeypatch.setitem(claude, "adversary", claude["profiler"])
    with pytest.raises(SeparationError):
        await start()


@pytest.mark.parametrize(
    ("profile", "file"), [("local", "config.yaml"), ("claude", "config.claude.yaml")]
)
def test_the_proxy_routes_each_slot_to_the_model_the_check_sees(profile: Any, file: str) -> None:
    routes = yaml.safe_load((_ROOT / "gateway" / file).read_text())["model_list"]
    routed = {r["model_name"]: r["litellm_params"]["model"].split("/", 1)[1] for r in routes}
    known = {slot: model.name for slot, model in _SLOT_MODELS[profile].items()}
    assert routed == {slot: known[slot] for slot in routed}
    assert {"profiler", "anonymizer", "feedback_adversary", "adversary", "judge"} <= routed.keys()


@both_processes
@pytest.mark.parametrize("name", [n.upper() for n in ForbiddenKeySettings.model_fields])
@pytest.mark.parametrize("source", ["environment", "env file"])
async def test_refuses_to_start_with_a_key_of_the_proxy(
    start: Start, name: str, source: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if source == "environment":
        monkeypatch.setenv(name, "sk-secret-value")
    else:
        (tmp_path / ".env").write_text(f"{name}=sk-secret-value\n")
    with pytest.raises(ProviderKeyLeakError, match=name) as error:
        await start()
    assert "sk-secret-value" not in str(error.value)


@both_processes
@pytest.mark.parametrize("key", ["sk-ant-something", "sk-master-something"])
async def test_refuses_another_key_in_place_of_the_virtual_key(
    start: Start, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LITELLM_VIRTUAL_KEY", key)
    get_gateway_settings.cache_clear()
    with pytest.raises(ProviderKeyLeakError):
        await start()


def test_only_the_proxy_container_can_read_the_provider_key() -> None:
    services = yaml.safe_load((_ROOT / "docker-compose.yml").read_text())["services"]
    assert [n for n, s in services.items() if "gateway/.env" in str(s.get("env_file"))] == [
        "litellm-claude"
    ]
    # A service that mounts the repository would see gateway/.env, its own and those of the git
    # worktrees under .claude, so both folders are masked there.
    mounts_repo = {n: s for n, s in services.items() if ".:/app" in s.get("volumes", [])}
    assert mounts_repo
    for name, service in mounts_repo.items():
        assert {"/app/gateway", "/app/.claude"} <= set(service.get("tmpfs", [])), name
