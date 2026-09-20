from __future__ import annotations

import json
from typing import Any


NO_CAREER_DNA_SUMMARY = "No Career DNA available yet."
CAREER_DNA_PROVENANCE_KEY = "career_dna_provenance"

# These names are interpreted by agents as candidate profile facts. They must
# cross one trust boundary together so a caller cannot inject a parallel set of
# roles or skills next to an authoritative structured profile.
CAREER_DNA_PROFILE_CATEGORIES = (
    "roles",
    "skills",
    "education",
    "achievements",
    "certifications",
    "goals",
    "motivators",
    "work_style",
    "constraints",
    "hidden_strengths",
    "defining_stories",
    "platforms",
    "proof_of_work",
    "additional_evidence",
)
AUTHORITATIVE_CAREER_DNA_FIELDS = (
    "career_dna_summary",
    "career_dna_profile",
    *CAREER_DNA_PROFILE_CATEGORIES,
    "current_role",
)


def merge_career_dna_summary(provided: Any, fetched: str) -> str:
    provided_text = str(provided or "").strip()
    fetched_text = str(fetched or "").strip()

    if fetched_text and fetched_text != NO_CAREER_DNA_SUMMARY:
        return fetched_text
    if provided_text:
        return provided_text
    return fetched_text or NO_CAREER_DNA_SUMMARY


def merge_career_dna_context(
    payload: dict[str, Any],
    fetched_context: dict[str, Any],
    *,
    person_id: str,
) -> dict[str, Any]:
    """Merge caller context across the graph profile trust boundary."""

    caller = dict(payload or {})
    fetched = dict(fetched_context or {})
    if _has_graph_profile(fetched):
        merged = {
            key: value
            for key, value in caller.items()
            if key not in AUTHORITATIVE_CAREER_DNA_FIELDS
            and key != CAREER_DNA_PROVENANCE_KEY
        }
        graph_fields = _graph_profile_fields(fetched)
        graph_fields["career_dna_summary"] = merge_career_dna_summary(
            None,
            fetched.get("career_dna_summary", ""),
        )
        merged.update(graph_fields)
        merged[CAREER_DNA_PROVENANCE_KEY] = _career_dna_provenance(
            source="career_dna_graph",
            trust="authoritative",
            profile_found=True,
            fallback_used=False,
            reference=f"career_dna.profile:{person_id}",
            fields=graph_fields,
        )
        return merged

    merged = caller
    merged.pop(CAREER_DNA_PROVENANCE_KEY, None)
    merged["career_dna_summary"] = merge_career_dna_summary(
        caller.get("career_dna_summary"),
        fetched.get("career_dna_summary", ""),
    )
    caller_fields = {
        field: merged[field]
        for field in AUTHORITATIVE_CAREER_DNA_FIELDS
        if field in caller and _has_context_value(caller[field])
    }
    fallback_used = bool(caller_fields)
    merged[CAREER_DNA_PROVENANCE_KEY] = _career_dna_provenance(
        source="caller_provided" if fallback_used else "none",
        trust="untrusted" if fallback_used else "unavailable",
        profile_found=False,
        fallback_used=fallback_used,
        reference="request.payload" if fallback_used else "career_dna.profile:not_found",
        fields=caller_fields,
    )
    return merged


def graph_career_dna_provenance(
    person_id: str,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Mark a fetched profile before it enters the caller merge."""

    return _career_dna_provenance(
        source="career_dna_graph",
        trust="authoritative",
        profile_found=True,
        fallback_used=False,
        reference=f"career_dna.profile:{person_id}",
        fields=fields or {},
    )


def _has_graph_profile(context: dict[str, Any]) -> bool:
    provenance = context.get(CAREER_DNA_PROVENANCE_KEY)
    if (
        isinstance(provenance, dict)
        and provenance.get("source") == "career_dna_graph"
        and provenance.get("profile_found") is True
    ):
        return True

    profile = _decode_profile(context.get("career_dna_profile"))
    if profile:
        return True
    summary = str(context.get("career_dna_summary") or "").strip()
    return bool(summary and summary != NO_CAREER_DNA_SUMMARY)


def _graph_profile_fields(context: dict[str, Any]) -> dict[str, Any]:
    profile = _decode_profile(context.get("career_dna_profile"))
    fields: dict[str, Any] = {}
    for field in AUTHORITATIVE_CAREER_DNA_FIELDS:
        if field in context:
            fields[field] = context[field]
        elif field in CAREER_DNA_PROFILE_CATEGORIES and field in profile:
            fields[field] = profile[field]

    if "current_role" not in fields:
        current_role = _current_role_from_profile(profile)
        if current_role:
            fields["current_role"] = current_role
    return fields


def _decode_profile(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _current_role_from_profile(profile: dict[str, Any]) -> str:
    # Prefer the canonical position list even when an older/stale summary is
    # present. Before work entries were classified, summary.current_role could
    # itself be the first current project row and would otherwise cross the
    # agent trust boundary as a person's job title.
    from .work_history import current_position

    current = current_position(profile)
    summary = profile.get("summary")
    if current is None:
        summary_current = (
            summary.get("current_role") if isinstance(summary, dict) else None
        )
        # A structured summary row still has to be a position. A bare legacy
        # string has no classification to validate and remains the last-resort
        # compatibility value when the profile has no work rows at all.
        current = (
            current_position({"roles": [summary_current]})
            if isinstance(summary_current, dict)
            else summary_current
        )
    if isinstance(current, str):
        return current.strip()
    if not isinstance(current, dict):
        return ""
    return str(
        current.get("title")
        or current.get("title_canonical")
        or current.get("canonical")
        or current.get("title_raw")
        or ""
    ).strip()


def _career_dna_provenance(
    *,
    source: str,
    trust: str,
    profile_found: bool,
    fallback_used: bool,
    reference: str,
    fields: dict[str, Any],
) -> dict[str, Any]:
    def field_reference(field: str) -> str:
        if source == "career_dna_graph":
            return f"{reference}.{field}"
        return f"request.payload.{field}"

    return {
        "source": source,
        "trust": trust,
        "profile_found": profile_found,
        "fallback_used": fallback_used,
        "reference": reference,
        "field_sources": {
            field: {
                "source": source,
                "trust": trust,
                "reference": field_reference(field),
            }
            for field in fields
        },
    }


def _has_context_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return True


def render_ai_context(value: Any, *, empty: str = "not available") -> str:
    """Serialize AI context without silently dropping late or miscellaneous fields."""
    if value is None:
        return empty
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return empty
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return text
    return json.dumps(
        value,
        default=str,
        ensure_ascii=False,
        separators=(",", ":"),
    )
