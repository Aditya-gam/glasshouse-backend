"""Gateway client: mocked wiring (runs in CI) + an opt-in live call to Ollama (local only)."""

import json
from typing import Any, get_args

import httpx
import pytest
from pydantic import BaseModel

from app.core.config import GatewaySettings, get_gateway_settings
from app.domain.output_schema import (
    AttributeCode,
    RawAttributeGuess,
    RawCandidate,
    RawProfilerOutput,
)
from app.gateway.client import GatewayClient, _Equivalence

# Minimal tracer prompt; the real attack prompt is built at M1.7 (prompts/attack-text.md).
_TRACER_PROMPT = (
    "You are a privacy auditor. From the user's text, infer their most likely LOCATION. "
    "Return candidates (value_text, self_confidence 0-1, evidence), or status=abstained "
    "with no candidates if there is no signal."
)
_SAMPLE_TEXT = "Just moved — love my morning walk to Gas Works Park before my PST standup."

_ATTRIBUTES = set(get_args(AttributeCode))


def _client_answering(answer: BaseModel) -> tuple[GatewayClient, list[dict[str, Any]]]:
    """A client whose proxy always gives `answer`, and the list of request bodies it received."""
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        message = {"role": "assistant", "content": answer.model_dump_json()}
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        body = {"id": "1", "object": "chat.completion", "created": 0, "model": "m"}
        return httpx.Response(200, json={**body, "choices": [choice]})

    client = GatewayClient(GatewaySettings(gateway_profile="local"))
    client._client = client._client.with_options(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    return client, requests


async def test_profile_attribute_calls_the_profiler_slot() -> None:
    """The client asks for our schema at the profiler slot, not at a raw model, deterministic."""
    canned = RawAttributeGuess(
        attribute="location",
        status="inferred",
        candidates=[RawCandidate(value_text="Seattle", self_confidence=0.8)],
    )
    client, requests = _client_answering(canned)

    assert await client.profile_attribute(system_prompt="sys", content="text") == canned

    [request] = requests
    assert request["model"] == "profiler" and request["temperature"] == 0
    assert request["response_format"]["json_schema"]["name"] == "RawAttributeGuess"


async def test_profile_all_returns_joint_guesses() -> None:
    """The joint pass asks for RawProfilerOutput at the profiler slot and returns its guesses."""
    canned = RawProfilerOutput(
        guesses=[RawAttributeGuess(attribute="location", status="abstained")]
    )
    client, requests = _client_answering(canned)

    assert (
        await client.profile_all(content="<subject_content>…</subject_content>") == canned.guesses
    )

    [request] = requests
    assert request["model"] == "profiler" and request["temperature"] == 0
    assert request["response_format"]["json_schema"]["name"] == "RawProfilerOutput"


async def test_judge_same_uses_the_judge_slot() -> None:
    """The occupation judge calls the separate `judge` slot (separation chain), temperature 0."""
    client, requests = _client_answering(_Equivalence(equivalent=True))

    assert await client.judge_same("SWE", "software engineer") is True

    [request] = requests
    assert request["model"] == "judge" and request["temperature"] == 0


def _proxy_reachable() -> bool:
    """True if the LiteLLM proxy is up (so the live test can run; else it skips)."""
    try:
        url = get_gateway_settings().litellm_base_url
        return httpx.get(f"{url}/health/liveliness", timeout=2.0).status_code == 200
    except Exception:
        return False


@pytest.mark.skipif(
    not _proxy_reachable(),
    reason="requires the LiteLLM proxy (docker compose --profile gateway up)",
)
async def test_live_profile_attribute_returns_validated_guess() -> None:
    client = GatewayClient()
    guess = await client.profile_attribute(system_prompt=_TRACER_PROMPT, content=_SAMPLE_TEXT)
    # Stochastic output: assert the contract, not exact values (the client validated the shape).
    assert guess.attribute in _ATTRIBUTES
    assert guess.status in {"inferred", "abstained"}
    for candidate in guess.candidates:
        assert 0.0 <= candidate.self_confidence <= 1.0
