"""Which of a profile's work entries are positions.

career_dna_service keeps one graph row per project a resume lists as well as
per job, and serves the grouping as ``positions`` (see its work_history
module, which owns the rule). This side reads that rather than re-deriving
it, so the Brain and the graph never disagree about how many jobs someone has
had. A payload from before the field existed carries only ``roles``; those
rows are labelled with ``entry_kind`` where the extractor saw them, and read
as employment where it did not.

This is deliberately not an import of career_dna_service: the Brain has no
Neo4j dependency and must keep it that way (AGENTS.md section 1).
"""

from __future__ import annotations

from typing import Any


WORK_ENTRY_KINDS = frozenset({"employment", "engagement", "project"})


def _kind(role: dict[str, Any]) -> str:
    value = str(role.get("entry_kind") or "").strip().casefold()
    return value if value in WORK_ENTRY_KINDS else "employment"


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in (value or []) if isinstance(row, dict)] if isinstance(value, list) else []


def positions(profile: Any) -> list[dict[str, Any]]:
    """The positions held, most recent first where the graph said so."""
    if not isinstance(profile, dict):
        return []
    listed = profile.get("positions")
    if isinstance(listed, list):
        return _rows(listed)
    return [
        role for role in _rows(profile.get("roles"))
        if _kind(role) == "employment"
    ]


def projects(profile: Any) -> list[dict[str, Any]]:
    """Everything that is not a position: the work delivered inside them."""
    if not isinstance(profile, dict):
        return []
    listed = profile.get("positions")
    if isinstance(listed, list):
        nested = [e for p in _rows(listed) for e in _rows(p.get("engagements"))]
        return nested + _rows(profile.get("standalone_projects"))
    return [
        role for role in _rows(profile.get("roles"))
        if _kind(role) != "employment"
    ]


def current_position(profile: Any) -> dict[str, Any] | None:
    """The position held now - never a project delivered inside one."""
    held = positions(profile)
    return next((r for r in held if r.get("is_current")), held[0] if held else None)
