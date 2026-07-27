from __future__ import annotations

import uuid
from typing import Any


_ACCOUNT_NAMESPACE = uuid.UUID("8335bb1e-8e8d-4c70-a155-3ffc89289b1d")
_GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}


def provider_subject_person_id(provider: str, subject: str) -> str:
    """Map an external provider subject to the platform's stable person ID."""
    normalized_provider = str(provider or "").strip().lower()
    normalized_subject = str(subject or "").strip()
    if not normalized_provider or not normalized_subject:
        raise ValueError("provider and subject are required")
    if normalized_provider == "google":
        # Preserve the release OIDC identity and its erasure tombstones. Google
        # subjects are opaque, stable, and contain no user email or display data.
        return normalized_subject
    return str(
        uuid.uuid5(
            _ACCOUNT_NAMESPACE,
            f"{normalized_provider}:{normalized_subject}",
        )
    )


def oidc_person_id(claims: dict[str, Any]) -> str:
    """Keep generic OIDC IDs stable and unify Google OIDC with Google sessions."""
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("token has no subject")
    normalized_subject = subject.strip()
    if str(claims.get("iss") or "").strip() in _GOOGLE_ISSUERS:
        return provider_subject_person_id("google", normalized_subject)
    return normalized_subject
