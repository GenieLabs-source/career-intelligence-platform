from __future__ import annotations

import os

from .base import StorageProvider


class R2Storage(StorageProvider):
    """
    S3-compatible private-object adapter used for Cloudflare R2 and AWS S3.

    Cloudflare R2 may use an explicit R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY
    pair. AWS deployments should set R2_USE_DEFAULT_CREDENTIAL_CHAIN=true so
    boto3 obtains short-lived credentials from the ECS task role instead.
    """
    name = "r2"

    _TRUE_VALUES = frozenset({"1", "true", "yes", "on"})

    def __init__(self) -> None:
        self.account = os.environ.get("R2_ACCOUNT_ID", "").strip()
        self.access_key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
        self.secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
        self.bucket = os.environ.get("R2_BUCKET", "").strip()
        explicit_endpoint = os.environ.get("R2_ENDPOINT", "").strip()
        account_endpoint = (
            f"https://{self.account}.r2.cloudflarestorage.com"
            if self.account
            else ""
        )
        self.endpoint = explicit_endpoint or account_endpoint
        self.region = os.environ.get("R2_REGION", "").strip() or "auto"
        self.use_default_credential_chain = (
            os.environ.get("R2_USE_DEFAULT_CREDENTIAL_CHAIN", "").strip().lower()
            in self._TRUE_VALUES
        )
        self._client = None

    def configured(self) -> bool:
        explicit_pair = bool(self.access_key and self.secret_key)
        partial_pair = bool(self.access_key) != bool(self.secret_key)
        credential_source_ready = bool(
            explicit_pair
            or (self.use_default_credential_chain and not partial_pair)
        )
        return bool(
            self.bucket
            and self.endpoint
            and not partial_pair
            and credential_source_ready
        )

    def _c(self):
        if self._client is None:
            if not self.configured():
                raise RuntimeError("object storage credential source is not configured")

            import boto3
            from botocore.config import Config

            client_options = {
                "endpoint_url": self.endpoint,
                "config": Config(signature_version="s3v4"),
                "region_name": self.region,
            }
            if self.access_key and self.secret_key:
                client_options.update(
                    aws_access_key_id=self.access_key,
                    aws_secret_access_key=self.secret_key,
                )
            self._client = boto3.client("s3", **client_options)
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
