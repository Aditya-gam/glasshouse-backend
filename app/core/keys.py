"""The one format our own secret keys may have."""

import re

_RANDOM_KEY = re.compile(r"[0-9a-fA-F]{64}")


class InvalidKeyError(RuntimeError):
    """A key is missing or is not 256 random bits in hex. Never says what the value was."""

    def __init__(self, variable: str) -> None:
        super().__init__(
            f"{variable} must be exactly 64 hexadecimal characters. "
            "Generate one with: openssl rand -hex 32"
        )


def require_random_key(variable: str, value: str | None) -> str:
    """Return `value` if it looks like `openssl rand -hex 32`; raise otherwise.

    The format can't prove a key random, but it stops what does go wrong: an empty value, a
    password, a `.env` comment read as the value.
    """
    if value is None or not _RANDOM_KEY.fullmatch(value):
        raise InvalidKeyError(variable)
    return value
