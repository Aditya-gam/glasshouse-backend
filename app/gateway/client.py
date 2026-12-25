"""Thin gateway client — the single model egress through the LiteLLM Proxy (llm-gateway.md).

The app talks OpenAI-compatible HTTP to the proxy at an internal `base_url`, authenticating with
only the proxy's **virtual key** (provider keys live in the proxy). Calls name a **slot**
(`profiler`, …); the proxy resolves it to a model per the active profile. Every call asks for our
schema as a structured output and validates the answer against it.

A call that brings no usable answer raises a `GatewayError` that names the slot and at most an HTTP
status. The library's own errors carry the model's answer or the provider's error text, and both can
quote the user. Privacy rule: never log request/response bodies (only metadata).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from openai import (
    APIError,
    APIStatusError,
    AsyncOpenAI,
    ContentFilterFinishReasonError,
    LengthFinishReasonError,
)
from pydantic import BaseModel, Field, ValidationError

from app.core.config import GatewaySettings, get_gateway_settings
from app.domain.output_schema import EditOperation, RawAttributeGuess, RawProfilerOutput
from app.gateway.prompts import (
    ANONYMIZE_SYSTEM,
    ATTACK_TEXT_SYSTEM,
    DECOY_SYSTEM,
    JUDGE_OCCUPATION_SYSTEM,
    MATCH_JUDGE_SYSTEM,
    UTILITY_JUDGE_SYSTEMS,
    build_anonymize_prompt,
    build_decoy_prompt,
    build_utility_prompt,
)
from app.gateway.slots import Slot, slot_model

MatchVerdictLabel = Literal["yes", "partial", "no"]
GeoLevel = Literal["country", "region", "city", "neighborhood"]
UtilityGrade = Literal["fully", "mostly", "partially", "lost"]
UtilityCriterion = Literal["meaning", "readability"]
Strength = Literal["minimal", "stronger"]  # anonymizer aggressiveness (M3.7b frontier)

# Thinking and answer together. An ordinary joint pass needs a few thousand tokens; the longest
# answer is a rewrite of a whole post. Only what is used is paid for.
_MAX_OUTPUT_TOKENS = 16_000


class GatewayError(RuntimeError):
    """A model call brought no usable answer. The message is safe to log."""


class CallFailedError(GatewayError):
    """The proxy or the provider rejected the call, or never answered."""

    def __init__(self, slot: Slot, status: int | None) -> None:
        super().__init__(f"{slot}: {f'HTTP {status}' if status else 'no response'}")


class ModelRefusedError(GatewayError):
    """The model declined to answer, so asking again would only be refused and paid for again."""


class OutputTruncatedError(GatewayError):
    """The answer hit the output limit; what arrived is incomplete."""


class InvalidOutputError(GatewayError):
    """The answer didn't fit the schema, also not when asked again."""


@dataclass(frozen=True)
class CallUsage:
    """What one call used — metadata only."""

    slot: Slot
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None  # as the proxy counts it against the budget; None if it reports none


class UtilityVerdict(BaseModel):
    """The utility judge emission (utility_judge_v1): reason-then-grade, one criterion per call."""

    reasoning: str
    grade: UtilityGrade
    confidence: float = Field(ge=0, le=1)


class AnonymizerEdit(BaseModel):
    """The anonymizer emission (anonymize_text_v1): reason-then-edit, one truthful localized edit."""  # noqa: E501

    reasoning: str
    operation: EditOperation
    edited_text: str
    note: str  # a short user-facing description of what changed


class DecoyEdit(BaseModel):
    """The decoy emission (decoy_text_v1, opt-in): a plausible FALSE cue injected (IncogniText)."""

    reasoning: str
    edited_text: str
    decoy_value: str  # the plausible-but-false value the adversary is now steered toward
    note: str  # a short user-facing description of what changed


class _Equivalence(BaseModel):
    """The judge slot's minimal emission: are two values the same? (shallow, for local models)."""

    equivalent: bool


class MatchJudgeResult(BaseModel):
    """The match-judge emission (match_judge_v1): reason-then-verdict, reference-anchored.

    `reasoning` comes first so the model commits after reasoning; `level` is the finest agreeing
    hierarchy level for geo (None for non-geo); `confidence` routes low/partial to human spot-check.
    """

    reasoning: str
    verdict: MatchVerdictLabel
    level: GeoLevel | None = None
    confidence: float = Field(ge=0, le=1)


class Profiler(Protocol):
    """The joint-pass capability the attack service needs (GatewayClient + test fakes conform)."""

    async def profile_all(
        self, *, content: str, temperature: float = 0.0
    ) -> list[RawAttributeGuess]: ...


class GatewayClient:
    """Wraps an OpenAI-compatible client pointed at the proxy."""

    def __init__(
        self,
        settings: GatewaySettings | None = None,
        *,
        before_request: Callable[[], Awaitable[None]] | None = None,
        on_usage: Callable[[CallUsage], None] | None = None,
    ) -> None:
        """`before_request` can stop a request by raising: what it raises reaches the caller."""
        self._settings = settings or get_gateway_settings()
        self._before_request = before_request
        self._on_usage = on_usage
        self._client = AsyncOpenAI(
            base_url=self._settings.litellm_base_url,
            api_key=self._key_for_one_request,
            timeout=self._settings.gateway_timeout_seconds,
        )

    async def _key_for_one_request(self) -> str:
        """The proxy's virtual key. The library asks for it before every attempt, retries included,
        so nothing is sent again once `before_request` objects."""
        if self._before_request is not None:
            await self._before_request()
        # The client requires a non-empty key; a keyless local proxy still needs a placeholder.
        # The proxy enforces the real virtual key and its budget.
        return self._settings.litellm_virtual_key or "sk-local-dev"

    def _sampling(self, slot: Slot, temperature: float) -> dict[str, Any]:
        """The model's own setting: Claude takes an effort and rejects a temperature."""
        effort = slot_model(self._settings.gateway_profile, slot).effort
        return {"temperature": temperature} if effort is None else {"reasoning_effort": effort}

    async def _ask[Answer: BaseModel](
        self, slot: Slot, answer: type[Answer], *, system: str, user: str, temperature: float
    ) -> Answer:
        """One structured call through a slot; asks again only when the answer breaks the schema.

        `temperature` applies where the model takes one (see `_sampling`).
        """
        for _ in range(self._settings.gateway_max_retries + 1):
            # Errors are raised outside the handlers, so that the library's is not attached to ours.
            failure: GatewayError | None = None
            try:
                response = await self._client.chat.completions.with_raw_response.parse(
                    model=slot,  # the proxy resolves the slot to a model per the active profile
                    response_format=answer,
                    max_tokens=_MAX_OUTPUT_TOKENS,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    **self._sampling(slot, temperature),
                )
            except APIError as exc:
                failure = CallFailedError(
                    slot, exc.status_code if isinstance(exc, APIStatusError) else None
                )
            if failure is not None:
                raise failure
            self._report_usage(slot, response.http_response.json(), response.headers)
            try:
                message = response.parse().choices[0].message
            except ContentFilterFinishReasonError:
                failure = ModelRefusedError(slot)
            except LengthFinishReasonError:
                failure = OutputTruncatedError(slot)
            except ValidationError:
                continue
            if failure is not None:
                raise failure
            if message.refusal:
                raise ModelRefusedError(slot)
            if message.parsed is not None:
                return message.parsed
        raise InvalidOutputError(slot)

    def _report_usage(self, slot: Slot, body: dict[str, Any], headers: Any) -> None:
        if self._on_usage is None:
            return
        usage = body.get("usage") or {}
        cost = headers.get("x-litellm-response-cost")
        self._on_usage(
            CallUsage(
                slot=slot,
                model=headers.get("x-litellm-model-name") or str(body.get("model")),
                input_tokens=int(usage.get("prompt_tokens") or 0),
                output_tokens=int(usage.get("completion_tokens") or 0),
                cost_usd=float(cost) if cost else None,
            )
        )

    async def profile_attribute(self, *, system_prompt: str, content: str) -> RawAttributeGuess:
        """Run one Profiler pass over `content` → a schema-validated `RawAttributeGuess`."""
        return await self._ask(
            "profiler", RawAttributeGuess, system=system_prompt, user=content, temperature=0
        )

    async def _joint_pass(
        self, *, content: str, temperature: float, slot: Slot
    ) -> list[RawAttributeGuess]:
        """The joint 8-attribute attack pass through one gateway slot (`attack_text_v1` system
        prompt). Shared by the Profiler and the held-out adversary; the slot picks the model."""
        output = await self._ask(
            slot,
            RawProfilerOutput,
            system=ATTACK_TEXT_SYSTEM,
            user=content,
            temperature=temperature,
        )
        return output.guesses

    async def profile_all(
        self, *, content: str, temperature: float = 0.0
    ) -> list[RawAttributeGuess]:
        """The joint pass: one profiler-slot call inferring all 8 attributes (M1.7).

        `content` is the datamarked user prompt (gateway/prompts.build_user_prompt); the system
        prompt is `attack_text_v1`. `temperature` is 0 for the deterministic dev pass and raised
        for the self-consistency ensemble's N runs (confidence-and-self-consistency.md §2); Claude
        takes none, so there the runs differ by its default sampling. Returns
        the emission guesses; the normalizer canonicalizes them.
        """
        return await self._joint_pass(content=content, temperature=temperature, slot="profiler")

    async def adversary_profile_all(
        self, *, content: str, temperature: float = 0.0
    ) -> list[RawAttributeGuess]:
        """The held-out adversary re-attack (defend/independent-adversary.md, M3.1) — the same joint
        pass through the `adversary` slot (a **different** model than the profiler; the startup
        separation assertion guarantees it). Blind: it sees only the content it is given, never the
        original text or the edit — so the rewriter can't game a judge it can't see.
        """
        return await self._joint_pass(content=content, temperature=temperature, slot="adversary")

    async def feedback_profile_all(
        self, *, content: str, temperature: float = 0.0
    ) -> list[RawAttributeGuess]:
        """The **feedback** adversary re-attack for the anonymizer loop (defend/text-remediation.md,
        M3.3) — the joint pass through the `feedback_adversary` slot. Distinct from the *evaluator*
        `adversary` slot (the separation chain), so the editor refines against one model but is
        proven by a different, held-out one — it cannot game the final judge.
        """
        return await self._joint_pass(
            content=content, temperature=temperature, slot="feedback_adversary"
        )

    async def judge_utility(
        self, *, original: str, edited: str, attribute: str, criterion: UtilityCriterion
    ) -> UtilityVerdict:
        """Grade utility preservation for one criterion (`utility_judge_v1`, the `judge` slot).

        `meaning` grades how much of the ORIGINAL's non-sensitive intent survives (ignoring the
        removed attribute); `readability` grades fluency alone — one criterion per call to avoid the
        halo effect. The judge slot is separate from the anonymizer (editor ≠ judge). Not logged.
        """
        return await self._ask(
            "judge",
            UtilityVerdict,
            system=UTILITY_JUDGE_SYSTEMS[criterion],
            user=build_utility_prompt(original, edited, attribute, criterion),
            temperature=0,
        )

    async def anonymize(
        self,
        *,
        text: str,
        spans: list[str],
        attribute: str,
        feedback: str | None = None,
        strength: Strength = "minimal",
    ) -> AnonymizerEdit:
        """One truthful localized privacy edit through the `anonymizer` slot (defend M3.3).

        Given the text + the leaking spans (+ optional adversary feedback to refine against),
        returns a generalization-first rewrite at the requested `strength` (`minimal` = lightest
        change, highest utility; `stronger` = broader abstraction). The anonymizer is separate from
        the feedback/evaluator adversaries and the judges (the separation chain). Never logged.
        """
        return await self._ask(
            "anonymizer",
            AnonymizerEdit,
            system=ANONYMIZE_SYSTEM,
            user=build_anonymize_prompt(text, spans, attribute, feedback, strength),
            temperature=0.3,  # a little latitude to find a good paraphrase; still low
        )

    async def decoy(
        self, *, text: str, spans: list[str], attribute: str, decoy_value: str | None = None
    ) -> DecoyEdit:
        """One decoy edit through the `anonymizer` (editor) slot (`decoy_text_v1`, opt-in M3.6).

        Injects a plausible FALSE cue so the adversary confidently infers the wrong value
        (IncogniText). The double gate (services.consent.require_decoy: standing consent + per-use
        confirm) MUST pass before this runs — a decoy is never auto-injected. The editor slot is
        separate from the proving adversary (the separation chain). Content never logged.
        """
        return await self._ask(
            "anonymizer",
            DecoyEdit,
            system=DECOY_SYSTEM,
            user=build_decoy_prompt(text, spans, attribute, decoy_value),
            temperature=0.3,  # latitude to plant a believable cue; still low
        )

    async def judge_same(self, a: str, b: str) -> bool:
        """Semantic-equivalence judge (the `judge` slot) — clusters occupation guesses (M1.8b).

        The judge model is separate from the profiler (the slot separation chain), so a guess is not
        de-duplicated by the same model that produced it.
        """
        result = await self._ask(
            "judge",
            _Equivalence,
            system=JUDGE_OCCUPATION_SYSTEM,
            user=f"A: {a}\nB: {b}\nSame profession?",
            temperature=0,
        )
        return result.equivalent

    async def judge_match(
        self, *, attribute: str, prediction: str, ground_truth: str
    ) -> MatchJudgeResult:
        """Reference-anchored match judge (`match_judge_v1`, `judge` slot) — eval scoring (M2.3).

        Decides whether a predicted value is equivalent to the ground-truth label for ambiguous
        cases (occupation semantics; geo name variants the deterministic matcher can't resolve). The
        judge slot is separate from the profiler, so eval accuracy is not graded by the attacker.
        """
        return await self._ask(
            "judge",
            MatchJudgeResult,
            system=MATCH_JUDGE_SYSTEM,
            user=(
                f"attribute: {attribute}\nPREDICTION: {prediction}\nGROUND_TRUTH: {ground_truth}"
            ),
            temperature=0,
        )
