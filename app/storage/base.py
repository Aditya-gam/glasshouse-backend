"""The object-store port (hexagonal) — what the app needs from blob storage, nothing more.

Adapters conform to this `Protocol`; the app depends on the interface, never on
the SDK. The store holds only app-encrypted ciphertext (write-paths D1, security rule 8), so these
are opaque-`bytes` operations keyed by a path. Keys are namespaced `u/{user_id}/…` so erasure and
retention can delete a user's objects by prefix.
"""

from typing import Protocol


class ObjectNotFound(KeyError):
    """A requested object key is absent from the store."""


class ObjectDeleteFailed(RuntimeError):
    """The store refused to delete some objects; they are still there, so the caller must retry."""


class ObjectStore(Protocol):
    """Blob storage, ciphertext only. All methods are async (non-blocking I/O)."""

    async def put(self, key: str, data: bytes) -> None:
        """Store `data` at `key`, overwriting any existing object."""
        ...

    async def get(self, key: str) -> bytes:
        """Return the bytes at `key`; raise `ObjectNotFound` if absent."""
        ...

    async def delete(self, key: str) -> None:
        """Delete `key`; a no-op if it does not exist."""
        ...

    async def delete_prefix(self, prefix: str) -> None:
        """Delete every object whose key starts with `prefix` (e.g. a user's `u/{id}/`).

        Idempotent; a no-op if nothing matches. Raises `ObjectDeleteFailed` if any object survives,
        and `ValueError` for an empty prefix, which would match every user's objects.
        """
        ...
