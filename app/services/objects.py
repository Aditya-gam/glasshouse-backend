"""Encrypted-object envelope (write-paths D1).

Content is encrypted app-side with AES-256-GCM under a random **per-object key**; that key is
wrapped in Postgres with the user's DEK (`object_keys` repo). The object store therefore holds only
ciphertext, the DEK never leaves the database, and deleting the DEK makes every wrapped object key —
and so every object — unrecoverable (crypto-shred), even one the erasure sweep missed. Keys are
namespaced `u/{user_id}/…` so erasure/retention can delete by prefix. Content and keys are never
logged. Pure composition over the `ObjectStore` port + the key-wrap repo (dependencies passed in).
"""

import base64
import os
from dataclasses import dataclass
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.ext.asyncio import AsyncConnection

from app.repositories import object_keys
from app.storage.base import ObjectStore

_NONCE_BYTES = 12  # AES-GCM standard nonce size
_KEY_BITS = 256


class ObjectUnrecoverable(RuntimeError):
    """The object key cannot be unwrapped — the owner's DEK is gone (crypto-shredded)."""


@dataclass(frozen=True)
class StoredObject:
    """What the caller persists beside its row: the store path + the wrapped per-object key (T2)."""

    key_path: str
    wrapped_key: bytes


def _user_prefix(owner_user_id: UUID) -> str:
    return f"u/{owner_user_id}/"


async def put_object(
    conn: AsyncConnection,
    store: ObjectStore,
    *,
    owner_user_id: UUID,
    data: bytes,
    master_key: str,
    prefix: str | None = None,
) -> StoredObject:
    """Encrypt `data` under a fresh key, store the ciphertext, and wrap the key under the DEK.

    The stored blob is `nonce + ciphertext + tag` (GCM); the plaintext never reaches the store. The
    key is wrapped before the upload, so a user without a DEK fails with nothing stored. The owner's
    erasure waits for `conn`'s transaction, so it can't miss an object that is still uploading.
    """
    object_key = AESGCM.generate_key(bit_length=_KEY_BITS)
    nonce = os.urandom(_NONCE_BYTES)
    blob = nonce + AESGCM(object_key).encrypt(nonce, data, None)
    segment = f"{prefix}/" if prefix else ""
    key_path = f"{_user_prefix(owner_user_id)}{segment}{uuid4()}"
    await object_keys.allow_object_write(conn, owner_user_id)
    wrapped_key = await object_keys.wrap_object_key(
        conn,
        owner_user_id=owner_user_id,
        key_b64=base64.b64encode(object_key).decode(),
        master_key=master_key,
    )
    await store.put(key_path, blob)
    return StoredObject(key_path=key_path, wrapped_key=wrapped_key)


async def get_object(
    conn: AsyncConnection,
    store: ObjectStore,
    *,
    key_path: str,
    wrapped_key: bytes,
    master_key: str,
) -> bytes:
    """Unwrap the object key (caller's DEK), fetch the blob, and AES-GCM open it.

    Raises `ObjectUnrecoverable` if the DEK is gone (shred; the failed lookup also aborts the
    caller's transaction), and `InvalidTag` if the ciphertext was tampered with or truncated.
    """
    key_b64 = await object_keys.unwrap_object_key(
        conn, wrapped_key=wrapped_key, master_key=master_key
    )
    if key_b64 is None:
        raise ObjectUnrecoverable(key_path)
    object_key = base64.b64decode(key_b64)
    blob = await store.get(key_path)
    if len(blob) < _NONCE_BYTES:
        raise InvalidTag  # truncated below the nonce; AESGCM would raise ValueError instead
    nonce, ciphertext = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
    return AESGCM(object_key).decrypt(nonce, ciphertext, None)


async def delete_object(store: ObjectStore, *, key_path: str) -> None:
    """Delete one stored object (the wrapped key is dropped by the caller with its row)."""
    await store.delete(key_path)


async def delete_user_objects(store: ObjectStore, *, owner_user_id: UUID) -> None:
    """Delete everything the user has stored; raises if any object survives."""
    await store.delete_prefix(_user_prefix(owner_user_id))
