"""S3 document storage (private bucket, server-side encryption). Needs the `aws` extra: `uv sync --extra aws`.

Select it with STORAGE=s3 and S3_BUCKET=<name> (optional S3_PREFIX, S3_REGION). Credentials come from the usual
boto3 chain (the EC2 instance role on AWS), never from this app's settings.
"""

from __future__ import annotations

import os
from typing import Any

from .storage import KEY_RE, LocalStorage, Storage


class S3Storage:
    """Same contract as LocalStorage: content-addressed keys, checked before any request, put is idempotent."""

    name = "s3"

    def __init__(self, bucket: str, prefix: str = "", region: str | None = None, client: Any = None) -> None:
        if not bucket:
            raise ValueError("S3_BUCKET is required when STORAGE=s3")
        if client is None:
            import boto3  # optional dependency

            client = boto3.client("s3", region_name=region)
        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self.client = client

    def _key(self, key: str) -> str:
        if not KEY_RE.fullmatch(key):
            raise ValueError(f"bad storage key {key!r}")
        return self.prefix + key

    def put(self, key: str, data: bytes) -> str:
        k = self._key(key)
        if not self._exists(k):
            self.client.put_object(Bucket=self.bucket, Key=k, Body=data, ServerSideEncryption="AES256")
        return key

    def _exists(self, k: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=k)
            return True
        except self.client.exceptions.ClientError as e:
            if e.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise

    def get(self, key: str) -> bytes:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"].read()
        except self.client.exceptions.NoSuchKey as e:
            raise FileNotFoundError(key) from e

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._key(key))


def make_storage(local_dir) -> Storage:
    """STORAGE=s3 + S3_BUCKET selects S3; anything else keeps the local folder."""
    if os.environ.get("STORAGE", "local").strip().lower() == "s3":
        env = os.environ
        return S3Storage(env.get("S3_BUCKET", ""), env.get("S3_PREFIX", ""), env.get("S3_REGION") or None)
    return LocalStorage(local_dir)
