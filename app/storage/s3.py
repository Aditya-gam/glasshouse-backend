"""S3-compatible object store adapter (aiobotocore) — MinIO in dev/CI, Cloudflare R2 at deploy.

Hides the SDK behind the `ObjectStore` port. The store receives **ciphertext only** (write-paths
D1, security rule 8); this adapter does no encryption. Endpoint + credentials come from
`StorageSettings` (env). The bucket is created on demand so a fresh MinIO/CI volume just works.
Never logs object contents or keys.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from aiobotocore.session import get_session
from botocore.config import Config
from botocore.exceptions import ClientError

from app.core.config import StorageSettings
from app.storage.base import ObjectNotFound

_MISSING_OBJECT = frozenset({"NoSuchKey", "404"})
_MISSING_BUCKET = frozenset({"NoSuchBucket", "404"})


def _error_code(exc: ClientError) -> str:
    code: str = exc.response.get("Error", {}).get("Code", "")
    return code


class S3ObjectStore:
    """`ObjectStore` over any S3-compatible endpoint. Checksums are left default; R2 quirks (the
    'when required' checksum mode) are revisited at deploy (M7), not here."""

    def __init__(self, settings: StorageSettings) -> None:
        self._settings = settings
        self._session = get_session()
        self._config = Config(
            s3={"addressing_style": "path" if settings.path_style else "auto"},
            signature_version="s3v4",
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

    async def _ensure_bucket(self, client: Any) -> None:
        try:
            await client.head_bucket(Bucket=self._settings.bucket)
        except ClientError as exc:
            if _error_code(exc) not in _MISSING_BUCKET:
                raise
            await client.create_bucket(Bucket=self._settings.bucket)

    async def put(self, key: str, data: bytes) -> None:
        async with self._client() as client:
            try:
                await client.put_object(Bucket=self._settings.bucket, Key=key, Body=data)
            except ClientError as exc:
                if _error_code(exc) not in _MISSING_BUCKET:
                    raise
                await self._ensure_bucket(client)
                await client.put_object(Bucket=self._settings.bucket, Key=key, Body=data)

    async def get(self, key: str) -> bytes:
        async with self._client() as client:
            try:
                response = await client.get_object(Bucket=self._settings.bucket, Key=key)
            except ClientError as exc:
                if _error_code(exc) in _MISSING_OBJECT:
                    raise ObjectNotFound(key) from exc
                raise
            async with response["Body"] as stream:
                body: bytes = await stream.read()
                return body

    async def delete(self, key: str) -> None:
        async with self._client() as client:
            await client.delete_object(Bucket=self._settings.bucket, Key=key)

    async def delete_prefix(self, prefix: str) -> None:
        async with self._client() as client:
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(Bucket=self._settings.bucket, Prefix=prefix):
                keys = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
                if keys:
                    await client.delete_objects(
                        Bucket=self._settings.bucket, Delete={"Objects": keys, "Quiet": True}
                    )
