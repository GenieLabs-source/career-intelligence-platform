"""What a person has paid for, asked of the service that knows.

This service serves the profile payload but has no billing store, so it cannot
decide on its own what to send. brain_api owns subscriptions and exposes the
resolved flags on an internal route; this is the client for it, using the
shared secret the Brain already uses in the other direction.

Two deliberate choices:

  Fail closed. If the lookup fails we withhold rather than serve, because the
  alternative turns a billing outage into a free-content giveaway. The caller
  is told the lookup failed so the page can say "we could not confirm your
  plan" instead of telling a paying customer to upgrade.

  Cache briefly. The profile read is already slow and this must not add a
  round-trip to every request. A short TTL is fine: a plan change takes effect
  within a minute, and checkout already invalidates the person's cache.
"""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import quote

import httpx


logger = logging.getLogger("career_dna.entitlements")

class EntitlementsUnavailable(RuntimeError):
    """The subscription service could not be reached."""


def _base_url() -> str:
    return os.environ.get("BRAIN_API_URL", "http://brain_api:8000").rstrip("/")


def _internal_headers() -> dict[str, str]:
    secret = os.environ.get("BRAIN_INTERNAL_SHARED_SECRET", "")
    return {"X-Brain-Internal-Secret": secret} if secret else {}


async def fetch_features(person_id: str) -> dict[str, Any]:
    """Resolved capability flags for a person.

    Raises EntitlementsUnavailable rather than guessing, so the caller can fail
    closed on the data and soft in the message.
    """
    if not person_id:
        raise EntitlementsUnavailable("no person id")

    from . import cache
    from memory import semantic as semantic_memory

    try:
        identity_epoch = await semantic_memory.person_identity_epoch(person_id)
    except semantic_memory.PersonErasedError as exc:
        raise EntitlementsUnavailable("identity is erased") from exc
    except Exception as exc:
        raise EntitlementsUnavailable("privacy state is unavailable") from exc

    cached = await cache.get_entitlements(person_id)
    if isinstance(cached, dict) and "features" in cached:
        try:
            async with semantic_memory.person_ingestion_guard(
                person_id,
                expected_identity_epoch=identity_epoch,
            ):
                pass
        except semantic_memory.PersonErasedError as exc:
            raise EntitlementsUnavailable("identity changed") from exc
        except Exception as exc:
            raise EntitlementsUnavailable("privacy state is unavailable") from exc
        return cached

    url = f"{_base_url()}/internal/entitlements/{quote(person_id, safe='')}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(url, headers=_internal_headers())
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        logger.warning(
            "entitlements_lookup_failed person_id=%s error_type=%s",
            person_id,
            type(exc).__name__,
        )
        raise EntitlementsUnavailable(str(exc)) from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("features"), dict):
        raise EntitlementsUnavailable("malformed entitlements response")

    try:
        await cache.set_entitlements(
            person_id,
            payload,
            identity_epoch=identity_epoch,
        )
    except (semantic_memory.PersonErasedError, cache.PersonCachePrivacyError) as exc:
        raise EntitlementsUnavailable("identity changed") from exc
    return payload


# Which parts of the profile payload each capability pays for.
#
# career_map and development_areas are absent on purpose: both are drawn in the
# browser from the skills list, and anyone entitled to skills already holds the
# underlying data. Gating them server-side would mean withholding skills from
# people who have paid for skills, so those two are presentation-only locks.
GATED_FIELDS: dict[str, tuple[str, ...]] = {
    "skills_intelligence": ("skills",),
    "evidence_vault": ("proof_of_work",),
    "work_style": ("work_style",),
    "future_career": ("goals", "motivators", "constraints"),
    "career_forecast": ("source_provenance", "career_stage", "salary_expectation"),
}


def apply_to_profile(
    profile: dict[str, Any],
    features: dict[str, bool],
) -> dict[str, Any]:
    """Remove what this person has not paid for, and say what was removed.

    The page needs the list: a section has to know it is locked rather than
    merely empty, or a paying customer with no data yet sees an upgrade prompt.
    """
    withheld: list[str] = []
    for feature, fields in GATED_FIELDS.items():
        if features.get(feature):
            continue
        withheld.append(feature)
        for field in fields:
            if field in profile:
                value = profile[field]
                profile[field] = [] if isinstance(value, list) else None
    profile["withheld_features"] = withheld
    return profile
