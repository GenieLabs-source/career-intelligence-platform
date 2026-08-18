from __future__ import annotations

import os

from .base import StorageProvider


class R2Storage(StorageProvider):
    """
    Cloudflare R2 (S3-compatible) adapter. Private bucket; access via presigned URLs.
    Set: R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET.
    (The same class works for AWS S3 / MinIO by pointing R2_ENDPOINT elsewhere.)
    """
    name = "r2"

    def __init__(self) -> None:
        self.account = os.environ.get("R2_ACCOUNT_ID", "")
        self.access_key = os.environ.get("R2_ACCESS_KEY_ID", "")
        self.secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "")
        self.bucket = os.environ.get("R2_BUCKET", "")
        self.endpoint = os.environ.get(
            "R2_ENDPOINT",
            f"https://{self.account}.r2.cloudflarestorage.com" if self.account else "",
        )
        self._client = None

    def configured(self) -> bool:
        return bool(self.access_key and self.secret_key and self.bucket and self.endpoint)

    def _c(self):
        if self._client is None:
            import boto3
            from botocore.config import Config
            self._client = boto3.client(
                "s3", endpoint_url=self.endpoint,
                aws_access_key_id=self.access_key, aws_secret_access_key=self.secret_key,
                config=Config(signature_version="s3v4"), region_name="auto",
            )
        return self._client

    def presigned_put(self, *, key: str, content_type: str, expires: int = 900) -> str:
        return self._c().generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "ContentType": content_type},
            ExpiresIn=expires,
        )

    def presigned_get(self, *, key: str, expires: int = 900) -> str:
        return self._c().generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires
        )

    def delete(self, *, key: str) -> None:
        self._c().delete_object(Bucket=self.bucket, Key=key)

    def delete_prefixes(self, *, prefixes: list[str]) -> int:
        client = self._c()
        deleted = 0
        for prefix in prefixes:
            while True:
                page = client.list_objects_v2(
                    Bucket=self.bucket,
                    Prefix=prefix,
                    MaxKeys=1000,
                )
                objects = [
                    {"Key": item["Key"]}
                    for item in page.get("Contents", [])
                    if item.get("Key")
                ]
                if not objects:
                    break
                response = client.delete_objects(
                    Bucket=self.bucket,
                    Delete={"Objects": objects, "Quiet": True},
                )
                errors = response.get("Errors") or []
                if errors:
                    raise RuntimeError("object prefix deletion was incomplete")
                deleted += len(objects)
        return deleted
