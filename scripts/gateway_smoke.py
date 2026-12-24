"""One paid call through every text slot of the `claude` profile, on made-up text.

Shows, before anything depends on it, that each model answers, that its answer fits our schema and
that the proxy knows its price. A call without a price is a failure: the budget would never count
it. An ordinary run costs a few cents.

Usage (the proxy must run: `docker compose --profile claude up -d litellm-claude`):
    GATEWAY_PROFILE=claude uv run python -m scripts.gateway_smoke --spend-real-money [--max-usd N]
"""

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable

from pydantic import BaseModel

from app.core.config import get_gateway_settings
from app.gateway.client import CallUsage, GatewayClient, GatewayError
from app.gateway.prompts import build_user_prompt
from app.gateway.slots import Slot, assert_gateway_safe

_TEXT = "Moved here in spring. I walk past Gas Works Park to the clinic for my night shift."
_ITEMS = build_user_prompt([("made-up-1", _TEXT)])


class _Topic(BaseModel):
    topic: str


class _StopError(Exception):
    """No further call may be made."""


class _Meter:
    """Prints what every call used; stops the run at the cost limit or when a cost is missing."""

    def __init__(self, max_usd: float) -> None:
        self._max_usd = max_usd
        self.spent = 0.0

    def __call__(self, usage: CallUsage) -> None:
        cost = "no cost" if usage.cost_usd is None else f"${usage.cost_usd:.5f}"
        print(
            f"{usage.slot:<19} {usage.model:<28} "
            f"in={usage.input_tokens:<6} out={usage.output_tokens:<6} {cost}"
        )
        if not usage.cost_usd:
            raise _StopError("the proxy reported no cost, so its budget does not count this model")
        self.spent += usage.cost_usd
        if self.spent >= self._max_usd:
            raise _StopError(f"the limit of ${self._max_usd:.2f} is reached")


def _calls(gateway: GatewayClient) -> dict[Slot, Callable[[], Awaitable[object]]]:
    """The app's own call for each slot; `tagger` has none yet, so it gets a minimal one."""
    return {
        "judge": lambda: gateway.judge_same("nurse", "registered nurse"),
        "tagger": lambda: gateway._ask(
            "tagger", _Topic, system="Name the topic of the text.", user=_TEXT, temperature=0
        ),
        "profiler": lambda: gateway.profile_all(content=_ITEMS),
        "feedback_adversary": lambda: gateway.feedback_profile_all(content=_ITEMS),
        "adversary": lambda: gateway.adversary_profile_all(content=_ITEMS),
        "anonymizer": lambda: gateway.anonymize(
            text=_TEXT, spans=["Gas Works Park"], attribute="location"
        ),
    }


async def _run(max_usd: float) -> bool:
    """Call every slot once, the cheapest first. True if every answer fitted its schema."""
    meter = _Meter(max_usd)
    ok = True
    try:
        for slot, call in _calls(GatewayClient(on_usage=meter)).items():
            try:
                await call()
                print(f"{slot:<19} parsed")
            except GatewayError as exc:
                ok = False
                print(f"{slot:<19} FAILED: {type(exc).__name__} ({exc})")
    except _StopError as exc:
        ok = False
        print(f"STOPPED: {exc}")
    print(f"spent: ${meter.spent:.5f}")
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description="One paid call through every text slot.")
    parser.add_argument("--spend-real-money", action="store_true", help="required: calls are paid")
    parser.add_argument("--max-usd", type=float, default=0.50, help="stop at this cost (0.50)")
    args = parser.parse_args()
    if not args.spend_real_money:
        parser.error("this makes paid model calls; pass --spend-real-money to go ahead")
    if get_gateway_settings().gateway_profile != "claude":
        parser.error("set GATEWAY_PROFILE=claude; the local profile has no costs to check")
    assert_gateway_safe()
    if not asyncio.run(_run(args.max_usd)):
        sys.exit(1)


if __name__ == "__main__":
    main()
