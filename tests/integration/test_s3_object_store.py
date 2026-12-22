"""Conformance (M5.W W0): the S3 adapter against a real S3-compatible server (SeaweedFS).

This is the list of store behaviours the app relies on; at M7 the same behaviours are checked
against Cloudflare R2. Every test gets its own bucket, which does not exist until the first upload.
"""

import asyncio
import json
from typing import Any

import httpx
import pytest
from botocore.exceptions import ClientError

from app.core.config import StorageSettings
from app.storage.base import ObjectDeleteFailed, ObjectNotFound
from app.storage.s3 import S3ObjectStore

_LISTING_PAGE = 1000  # the S3 maximum, and the adapter's page size


async def _keys(s3: Any, bucket: str) -> set[str]:
    page = await s3.list_objects_v2(Bucket=bucket)
    return {obj["Key"] for obj in page.get("Contents", [])}


@pytest.mark.parametrize("data", [b"\x00\xff binary \r\n", b""], ids=["binary", "empty"])
async def test_get_returns_the_bytes_that_were_put(
    object_store: S3ObjectStore, data: bytes
) -> None:
    await object_store.put("u/a/x", data)

    assert await object_store.get("u/a/x") == data


async def test_put_overwrites(object_store: S3ObjectStore) -> None:
    await object_store.put("u/a/x", b"first")
    await object_store.put("u/a/x", b"second")

    assert await object_store.get("u/a/x") == b"second"


async def test_get_of_a_missing_key_raises_not_found(object_store: S3ObjectStore) -> None:
    await object_store.put("u/a/x", b"data")

    with pytest.raises(ObjectNotFound):
        await object_store.get("u/a/y")


async def test_delete_removes_only_that_key_and_is_idempotent(object_store: S3ObjectStore) -> None:
    await object_store.put("u/a/x", b"data")
    await object_store.put("u/a/y", b"kept")

    await object_store.delete("u/a/x")
    await object_store.delete("u/a/x")

    with pytest.raises(ObjectNotFound):
        await object_store.get("u/a/x")
    assert await object_store.get("u/a/y") == b"kept"


async def test_a_store_with_no_bucket_yet_behaves_as_empty(object_store: S3ObjectStore) -> None:
    # Erasing a user before anyone has uploaded must succeed, not fail on the missing bucket.
    with pytest.raises(ObjectNotFound):
        await object_store.get("u/a/x")
    await object_store.delete("u/a/x")
    await object_store.delete_prefix("u/a/")


async def test_concurrent_first_uploads_all_succeed(object_store: S3ObjectStore) -> None:
    # Each upload finds no bucket and tries to create it; losing that race must not lose the data.
    await asyncio.gather(*(object_store.put(f"u/a/{i}", str(i).encode()) for i in range(8)))

    stored = await asyncio.gather(*(object_store.get(f"u/a/{i}") for i in range(8)))
    assert stored == [str(i).encode() for i in range(8)]


async def test_delete_prefix_spans_listing_pages_and_spares_other_users(
    object_store: S3ObjectStore, storage_settings: StorageSettings, s3: Any
) -> None:
    bucket = storage_settings.bucket
    others = {"u/ab/keep", "u/b/keep"}  # "u/ab/" shares the characters of "u/a", not the prefix
    await s3.create_bucket(Bucket=bucket)
    limit = asyncio.Semaphore(32)

    async def seed(key: str) -> None:
        async with limit:
            await s3.put_object(Bucket=bucket, Key=key, Body=b"x")

    folders = ("exports", "staging")
    mine = [f"u/a/{folders[i % 2]}/{i}" for i in range(_LISTING_PAGE + 5)]
    await asyncio.gather(*(seed(key) for key in (*mine, *others)))

    await object_store.delete_prefix("u/a/")

    assert await _keys(s3, bucket) == others


async def test_delete_prefix_raises_when_the_store_keeps_an_object(
    object_store: S3ObjectStore, storage_settings: StorageSettings, s3: Any
) -> None:
    # S3 reports per-object failures inside a 200; erasure must not mistake that for success.
    bucket = storage_settings.bucket
    await object_store.put("u/a/deletable", b"x")
    await object_store.put("u/a/locked", b"x")
    deny = {
        "Effect": "Deny",
        "Principal": "*",
        "Action": "s3:DeleteObject",
        "Resource": f"arn:aws:s3:::{bucket}/u/a/locked",
    }
    policy = json.dumps({"Version": "2012-10-17", "Statement": [deny]})
    await s3.put_bucket_policy(Bucket=bucket, Policy=policy)

    with pytest.raises(ObjectDeleteFailed):
        await object_store.delete_prefix("u/a/")

    assert await _keys(s3, bucket) == {"u/a/locked"}


async def test_delete_prefix_refuses_an_empty_prefix(object_store: S3ObjectStore) -> None:
    await object_store.put("u/a/x", b"data")

    with pytest.raises(ValueError, match="empty prefix"):
        await object_store.delete_prefix("")

    assert await object_store.get("u/a/x") == b"data"


@pytest.mark.parametrize(
    "wrong",
    [{"secret_access_key": "not-the-secret"}, {"access_key_id": "not-a-user"}],
    ids=["wrong-secret", "unknown-key"],
)
async def test_wrong_credentials_are_refused(
    object_store: S3ObjectStore, storage_settings: StorageSettings, wrong: dict[str, str]
) -> None:
    await object_store.put("u/a/x", b"data")
    intruder = S3ObjectStore(storage_settings.model_copy(update=wrong))

    for attempt in (
        intruder.get("u/a/x"),
        intruder.put("u/a/x", b"overwritten"),
        intruder.delete("u/a/x"),
        intruder.delete_prefix("u/a/"),
    ):
        with pytest.raises(ClientError) as refused:
            await attempt
        assert refused.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403

    assert await object_store.get("u/a/x") == b"data"


async def test_unsigned_requests_are_refused(
    object_store: S3ObjectStore, storage_settings: StorageSettings
) -> None:
    # SeaweedFS serves anonymous callers when it has no credentials configured.
    await object_store.put("u/a/x", b"data")
    url = f"{storage_settings.endpoint_url}/{storage_settings.bucket}/u/a/x"

    async with httpx.AsyncClient() as anonymous:
        responses = [
            await anonymous.get(url),
            await anonymous.put(url, content=b"overwritten"),
            await anonymous.delete(url),
        ]

    assert [response.status_code for response in responses] == [403, 403, 403]
    assert await object_store.get("u/a/x") == b"data"
