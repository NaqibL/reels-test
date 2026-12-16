"""Cloudflare R2 helpers (S3-compatible, through boto3)."""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any, Protocol

from .config import Settings


class Storage(Protocol):
    def upload_file(self, path: Path, key: str, content_type: str | None = None) -> None: ...
    def presigned_put(self, key: str, content_type: str, expires_s: int) -> str: ...
    def presigned_get(self, key: str, expires_s: int) -> str: ...
    def size(self, key: str) -> int | None: ...
    def delete(self, key: str) -> None: ...


def source_key(job_id: int, filename: str) -> str:
    """Key for an original file: jobs/<job_id>/source/<unique>_<safe name>."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).name).strip("._") or "file"
    return f"jobs/{job_id}/source/{uuid.uuid4().hex[:8]}_{safe[-80:]}"


class R2Storage:
    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self.bucket = settings.r2_bucket
        if client is None:
            import boto3
            from botocore.config import Config

            client = boto3.client(
                "s3",
                endpoint_url=f"https://{settings.r2_account_id}.r2.cloudflarestorage.com",
                aws_access_key_id=settings.r2_access_key_id,
                aws_secret_access_key=settings.r2_secret_access_key,
                region_name="auto",
                config=Config(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"}),
            )
        self._s3 = client

    def upload_file(self, path: Path, key: str, content_type: str | None = None) -> None:
        extra = {"ContentType": content_type} if content_type else None
        self._s3.upload_file(str(path), self.bucket, key, ExtraArgs=extra)

    def presigned_put(self, key: str, content_type: str, expires_s: int) -> str:
        return self._s3.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "ContentType": content_type},
            ExpiresIn=expires_s,
        )

    def presigned_get(self, key: str, expires_s: int) -> str:
        return self._s3.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires_s
        )

    def size(self, key: str) -> int | None:
        from botocore.exceptions import ClientError

        try:
            return int(self._s3.head_object(Bucket=self.bucket, Key=key)["ContentLength"])
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise

    def delete(self, key: str) -> None:
        self._s3.delete_object(Bucket=self.bucket, Key=key)
