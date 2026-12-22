"""S3-compatible object store adapter (aiobotocore) — SeaweedFS in dev/CI, Cloudflare R2 at deploy.

Hides the SDK behind the `ObjectStore` port. The store receives **ciphertext only** (write-paths
D1, security rule 8); this adapter does no encryption. Endpoint + credentials come from
`StorageSettings` (env). The bucket is created by the first upload, so until then a missing bucket
means an empty store, not an error. Never logs object contents or keys.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Any

from aiobotocore.session import get_session
from botocore.config import Config
from botocore.exceptions import ClientError

from app.core.config import StorageSettings, get_storage_settings
from app.storage.base import ObjectDeleteFailed, ObjectNotFound

_NO_SUCH_KEY = "NoSuchKey"
_NO_SUCH_BUCKET = "NoSuchBucket"
_BUCKET_ALREADY_OURS = "BucketAlreadyOwnedByYou"


def _error_code(exc: ClientError) -> str:
    code: str = exc.response.get("Error", {}).get("Code", "")
    return code


class S3ObjectStore:
    """`ObjectStore` over any S3-compatible endpoint. Build one per process and share it: the SDK
    loads its service model on the first call, and later calls reuse it."""

    def __init__(self, settings: StorageSettings) -> None:
        self._settings = settings
        self._session = get_session()
        self._config = Config(
            s3={"addressing_style": "path" if settings.path_style else "auto"},
            signature_version="s3v4",
            connect_timeout=5,
            read_timeout=60,
            retries={"mode": "standard", "total_max_attempts": 3},
            # The SDK's default extra checksums have been rejected by R2; GCM already authenticates
            # every blob, so send them only where the S3 API requires one (multi-object delete).
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[Any]:
        async with self._session.create_client(
            "s3",
            endpoint_url=self._settings.endpoint_url,
            aws_access_key_id=self._settings.access_key_id,
            aws_secret_access_key=self._settings.secret_access_key,
            region_name=self._settings.region,
            config=self._config,
        ) as client:
            yield client

    async def _create_bucket(self, client: Any) -> None:
        try:
            await client.create_bucket(Bucket=self._settings.bucket)
        except ClientError as exc:
            # A concurrent first upload won the race; the bucket is there, which is all we need.
            if _error_code(exc) != _BUCKET_ALREADY_OURS:
                raise

    async def put(self, key: str, data: bytes) -> None:
        async with self._client() as client:
            try:
                await client.put_object(Bucket=self._settings.bucket, Key=key, Body=data)
            except ClientError as exc:
                if _error_code(exc) != _NO_SUCH_BUCKET:
                    raise
                await self._create_bucket(client)
                await client.put_object(Bucket=self._settings.bucket, Key=key, Body=data)

    async def get(self, key: str) -> bytes:
        async with self._client() as client:
            try:
                response = await client.get_object(Bucket=self._settings.bucket, Key=key)
            except ClientError as exc:
                if _error_code(exc) in (_NO_SUCH_KEY, _NO_SUCH_BUCKET):
                    raise ObjectNotFound(key) from exc
                raise
            async with response["Body"] as stream:
                body: bytes = await stream.read()
                return body

    async def delete(self, key: str) -> None:
        async with self._client() as client:
            try:
                await client.delete_object(Bucket=self._settings.bucket, Key=key)
            except ClientError as exc:
                if _error_code(exc) != _NO_SUCH_BUCKET:
                    raise

    async def delete_prefix(self, prefix: str) -> None:
        if not prefix:
            raise ValueError("an empty prefix would delete every user's objects")
        failed = 0
        async with self._client() as client:
            paginator = client.get_paginator("list_objects_v2")
            try:
                async for page in paginator.paginate(Bucket=self._settings.bucket, Prefix=prefix):
                    keys = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
                    if keys:
                        response = await client.delete_objects(
                            Bucket=self._settings.bucket, Delete={"Objects": keys, "Quiet": True}
                        )
                        # Per-object failures arrive inside a 200 response, not as an exception.
                        failed += len(response.get("Errors", []))
            except ClientError as exc:
                if _error_code(exc) != _NO_SUCH_BUCKET:
                    raise
        if failed:
            raise ObjectDeleteFailed(f"{failed} object(s) could not be deleted")


@lru_cache(maxsize=1)
def default_object_store() -> S3ObjectStore:
    """The process-wide store, shared by the API and the workers."""
    return S3ObjectStore(get_storage_settings())
