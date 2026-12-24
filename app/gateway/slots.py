"""Model slots + the startup safety checks (llm-gateway.md §47).

Slots are capability roles the proxy resolves to concrete models per profile; the app passes the
**slot name** to the proxy and never sees provider keys. Checked at startup, in the API and in the
worker, fail-closed in every environment:

  - **Separation chain** — `profiler ≠ anonymizer ≠ feedback_adversary ≠ adversary ≠ judge` resolve
    to distinct models, so the defend proof is never graded by the model the edit was tuned to beat
    (defend/text-remediation.md §1). In the `claude` profile all five are Claude models: a
    different model that is not told what was edited, not another company's.
  - **Key boundary** — no provider key, and not the proxy's admin key, is readable by the app.

The map mirrors `gateway/config*.yaml`, the proxy's routing: changing a slot's model means updating
both. It also holds what each model accepts, because the proxy no longer drops rejected settings.
"""

from dataclasses import dataclass
from typing import Literal

from app.core.config import (
    ForbiddenKeySettings,
    GatewayProfile,
    GatewaySettings,
    get_gateway_settings,
)

Slot = Literal[
    "profiler",
    "vlm",
    "anonymizer",
    "adversary",
    "feedback_adversary",
    "judge",
    "inpaint",
    "tagger",
]
Effort = Literal["low", "medium", "high", "xhigh", "max"]


@dataclass(frozen=True)
class SlotModel:
    """The model behind a slot, and the request settings it accepts.

    `effort` is Claude's control over how much the model thinks. Claude rejects any `temperature`
    but the default, so a model has one or the other: with `effort` set, no temperature is sent and
    repeated runs differ by the model's own default sampling.
    """

    name: str
    effort: Effort | None = None


_SLOT_MODELS: dict[GatewayProfile, dict[Slot, SlotModel]] = {
    # Ollama, $0. Names need not be pulled until their slot is first used.
    "local": {
        "profiler": SlotModel("qwen2.5"),
        "vlm": SlotModel("qwen2.5-vl"),
        "anonymizer": SlotModel("phi4"),
        "feedback_adversary": SlotModel("mistral"),
        "adversary": SlotModel("llama3.2"),
        "judge": SlotModel("gemma3"),
        "inpaint": SlotModel("sdxl"),
        "tagger": SlotModel("qwen2.5"),
    },
    # Claude only. None of these is a "Covered Model", for which Anthropic keeps prompts and outputs
    # for 30 days (Opus 5.6 and Fable 5.2 are). No `vlm` or `inpaint` until M4.
    # The adversary makes most of the calls, so it is a Sonnet, but no weaker than the profiler. The
    # feedback adversary makes a few per edit, so edits can be refined against the stronger Opus.
    "claude": {
        "profiler": SlotModel("claude-sonnet-5", "medium"),
        "anonymizer": SlotModel("claude-opus-4-8", "medium"),
        "feedback_adversary": SlotModel("claude-opus-5-5", "medium"),
        "adversary": SlotModel("claude-sonnet-5-5", "medium"),
        "judge": SlotModel("claude-haiku-5-5", "medium"),
        "tagger": SlotModel("claude-haiku-5-5", "low"),
    },
}

# The defend separation chain: these slots must resolve to pairwise-distinct models.
_SEPARATION_CHAIN: tuple[Slot, ...] = (
    "profiler",
    "anonymizer",
    "feedback_adversary",
    "adversary",
    "judge",
)

# Anthropic's own prefix, and the one gateway/.env.example gives the proxy's admin key.
_NOT_A_VIRTUAL_KEY = ("sk-ant-", "sk-master-")


class SeparationError(RuntimeError):
    """A forbidden slot collision — the gateway fails closed at startup (rigor invariant)."""


class ProviderKeyLeakError(RuntimeError):
    """A key that belongs to the proxy is readable by the app."""


class SlotUnavailableError(RuntimeError):
    """The active profile has no model for this slot."""


def slot_model(profile: GatewayProfile, slot: Slot) -> SlotModel:
    """The model a slot resolves to under a profile."""
    model = _SLOT_MODELS[profile].get(slot)
    if model is None:
        raise SlotUnavailableError(f"slot '{slot}' has no model in profile '{profile}'")
    return model


def engine_pin(prompt_version: str, slot: Slot) -> str:
    """What produced a result: the prompt, the slot and, for a paid profile, the model + effort.

    Calibration is looked up by this string. With the model in it, figures measured on one model are
    never applied to another: after a change there is no figure until the benchmark has run again.
    """
    profile = get_gateway_settings().gateway_profile
    if profile == "local":
        return f"{prompt_version}@{slot}"
    model = slot_model(profile, slot)
    return f"{prompt_version}@{slot}:{model.name}+{model.effort}"


def assert_slot_separation(profile: GatewayProfile) -> None:
    """Fail closed unless the separation-chain slots resolve to pairwise-distinct models."""
    seen: dict[str, Slot] = {}
    for slot in _SEPARATION_CHAIN:
        model = slot_model(profile, slot).name
        clash = seen.get(model)
        if clash is not None:
            raise SeparationError(
                f"slot '{slot}' shares model '{model}' with '{clash}' under profile '{profile}'; "
                "the separation chain requires distinct models"
            )
        seen[model] = slot


def assert_no_provider_keys(settings: GatewaySettings) -> None:
    """Fail closed if the app can read a key that belongs to the proxy (environment or `.env`)."""
    leaked = [name.upper() for name, value in ForbiddenKeySettings().model_dump().items() if value]
    if settings.litellm_virtual_key.startswith(_NOT_A_VIRTUAL_KEY):
        leaked.append("LITELLM_VIRTUAL_KEY (it holds another key; use the one from gateway-key)")
    if leaked:
        raise ProviderKeyLeakError(
            f"remove from the app's environment and .env: {', '.join(leaked)}. "
            "Provider keys belong in gateway/.env, which only the proxy reads"
        )


def assert_gateway_safe() -> None:
    """Both startup checks; the API and the worker call this before doing anything else."""
    settings = get_gateway_settings()
    assert_no_provider_keys(settings)
    assert_slot_separation(settings.gateway_profile)
