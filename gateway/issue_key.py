"""Issue the app's virtual key: chat calls to the text slots only, and 60 US dollars in all, ever.

Runs inside the proxy container (`make gateway-key`), where the master key already is. Prints the
new key once, for `LITELLM_VIRTUAL_KEY` in the app's `.env`. Running it again fails: the alias is
taken, and a second key would carry a second budget.
"""

import json
import os
import sys
import urllib.error
import urllib.request

_KEY = {
    "key_alias": "glasshouse-app",
    "max_budget": 60.0,  # no budget_duration: it never resets
    "models": ["profiler", "anonymizer", "feedback_adversary", "adversary", "judge", "tagger"],
    # The one route the app calls. Without this the key also opens the proxy's /anthropic/* routes,
    # where a batch request can name any model and its cost is never counted.
    "allowed_routes": ["/chat/completions"],
}


def main() -> None:
    request = urllib.request.Request(
        "http://localhost:4000/key/generate",
        data=json.dumps(_KEY).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['LITELLM_MASTER_KEY']}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 — localhost
            key = json.load(response)
    except urllib.error.HTTPError as exc:
        sys.exit(f"No key was issued ({exc.code}). Was one issued before?")
    print(f"LITELLM_VIRTUAL_KEY={key['key']}")
    print(f"Budget: ${key['max_budget']:.2f} in total. Put the line above in the app's .env.")


if __name__ == "__main__":
    main()
