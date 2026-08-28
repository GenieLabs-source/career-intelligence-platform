from __future__ import annotations

from abc import ABC, abstractmethod


class StorageProvider(ABC):
    """
    Provider-agnostic object storage. R2 is the default; S3/MinIO are drop-ins
    (all S3-compatible) — same pattern as the voice / WhatsApp providers, no lock-in.
    Files live here permanently; only the signed access URLs are short-lived.
    """
    name: str = "base"

    @abstractmethod
    def configured(self) -> bool:
        """True when the bucket, endpoint, and credential source are configured."""

    @abstractmethod
    def presigned_put(self, *, key: str, content_type: str, expires: int = 900) -> str:
        """A short-lived URL the client uploads the file to directly."""

    @abstractmethod
    def presigned_get(self, *, key: str, expires: int = 900) -> str:
        """A short-lived URL to download/view a permanently-stored file."""

    @abstractmethod
    def delete(self, *, key: str) -> None:
        """Permanently remove an object."""

    @abstractmethod
    def delete_prefixes(self, *, prefixes: list[str]) -> int:
        """Delete every object under the supplied private prefixes."""
