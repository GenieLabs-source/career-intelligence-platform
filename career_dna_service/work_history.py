"""Positions, and the projects delivered inside them.

The extractor keeps every entry a resume lists under a work or projects
heading so that nothing is lost (86c10b67 - five of eight entries were once
dropped for having no dates). That means one graph row per project as well as
per job, and every reader that counted rows - the timeline, the Roles tile,
career velocity, the interview planner, the experience figure in semantic
memory - counted the projects as jobs. This is the one place that decides what
is a position, so the answers agree.

A row the extractor labelled (entry_kind) is what it says. Rows written before
the label existed carry none and read as employment, so the dates decide for
them: two entries at one employer where one sits entirely inside the other are
one position, and the entry the resume listed first leads. Nothing is dropped.
A project nests under the position it was delivered in; one with no position
to nest under stands on its own.

Mirrored in ui/starity-api.js (careerPositions), which has to make the same
call for profiles served before the API carried ``positions``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

EMPLOYMENT = "employment"
WORK_ENTRY_KINDS = frozenset({EMPLOYMENT, "engagement", "project"})

_DATE = re.compile(r"^(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?")
_OPEN_ENDED = frozenset({"present", "current", "now", "ongoing"})


def entry_kind(role: Any) -> str:
    """What kind of entry this is, defaulting to a position.

    A model that omits the field, or an extraction from before it existed,
    must never turn a real job into a project, so anything but a recognised
    value reads as employment.
    """
    if not isinstance(role, dict):
        return EMPLOYMENT
    value = str(role.get("entry_kind") or "").strip().casefold()
    return value if value in WORK_ENTRY_KINDS else EMPLOYMENT


def is_employment(role: Any) -> bool:
    return entry_kind(role) == EMPLOYMENT


def _legacy_unlabelled(role: Any) -> bool:
    """Whether the compatibility date heuristic may classify this row.

    New extraction rows carry an explicit ``entry_kind``.  An explicit
    employment row must remain a position even if it overlaps another role at
    the same employer (promotions and concurrent responsibilities are real).
    Only rows written before the field existed may use containment to infer
    that one of the duplicate-looking rows was a project.
    """
    if not isinstance(role, dict):
        return True
    if role.get("entry_kind_inferred") is True:
        return True
    if "entry_kind" not in role:
        return True
    return role.get("entry_kind") in (None, "")


def employer_key(role: dict) -> str:
    for key in ("employer", "company", "employer_canonical", "employer_raw"):
        value = role.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().casefold()
    return ""


def _day(value: Any) -> int | None:
    """A date as a day ordinal; a bare year or month is its first day.

    Days, not months: 2019-01-01 to 2024-12-31 is six years, and counting in
    months read it as 5.9 - the last month of every dated tenure went missing.
    """
    match = _DATE.match(str(value or "").strip())
    if not match:
        return None
    year, month, day = (int(group or 1) for group in match.groups())
    for candidate in ((year, month, day), (year, month, 1), (year, 1, 1)):
        try:
            return date(*candidate).toordinal()
        except ValueError:
            continue
    return None


@dataclass(frozen=True)
class Period:
    """Day ordinals; ``end`` is inf while the entry is open."""

    start: int | None
    end: float | None

    @property
    def last(self) -> float | None:
        # An entry with a start and no end happened at its start.
        return self.end if self.end is not None else self.start


def period(role: dict) -> Period:
    start = _day(role.get("start_date_raw") or role.get("start_date"))
    end_raw = role.get("end_date_raw") or role.get("end_date")
    end = _day(end_raw)
    # A dated end is the stronger evidence: a row that says both is_current
    # and "2024-12" ended in 2024, and letting the flag win stretched every
    # such tenure to today.
    if end is not None:
        return Period(start, end)
    if role.get("is_current") or str(end_raw or "").strip().casefold() in _OPEN_ENDED:
        return Period(start, math.inf)
    return Period(start, start)


def _within(outer: Period, inner: Period) -> bool:
    if outer.start is None or inner.start is None:
        return False
    return outer.start <= inner.start and inner.last <= outer.last


def _overlaps(a: Period, b: Period) -> bool:
    # Undated entries at the same employer are assumed to coincide.
    if a.start is None or b.start is None:
        return True
    return a.start <= b.last and b.start <= a.last


@dataclass
class Position:
    lead: dict
    period: Period
    key: str
    engagements: list[dict] = field(default_factory=list)


def _sequence(index: int, role: dict) -> tuple:
    try:
        return (0, float(role.get("sequence")), index)
    except (TypeError, ValueError):
        return (1, 0.0, index)


def _recency(position: Position) -> tuple:
    current = 0 if position.lead.get("is_current") else 1
    if position.period.start is None:
        return (current, 1, 0)
    return (current, 0, -position.period.start)


def group(roles: Any) -> tuple[list[Position], list[dict]]:
    """Positions most recent first, and the projects with nowhere to nest."""
    rows = [r for r in (roles or []) if isinstance(r, dict)]
    source_index = {id(role): index for index, role in enumerate(rows)}
    # Resume order first: the position is written before the work done in it.
    ordered = sorted(enumerate(rows), key=lambda item: _sequence(*item))
    positions: list[Position] = []
    standalone: list[dict] = []

    # Explicit jobs are authoritative. Build them first so a projects-first
    # resume can still attach that project to the job it was delivered in.
    for _, role in ordered:
        if not is_employment(role) or _legacy_unlabelled(role):
            continue
        positions.append(Position(role, period(role), employer_key(role)))

    # Old graph rows have no label. Preserve the compatibility heuristic for
    # those rows only: at one employer, two contained date ranges are one
    # position plus a nested engagement, with resume order choosing the lead.
    for _, role in ordered:
        if not is_employment(role) or not _legacy_unlabelled(role):
            continue
        key = employer_key(role)
        span = period(role)
        same = [p for p in positions if key and p.key == key]
        host = next(
            (
                p for p in same
                if _within(p.period, span) or _within(span, p.period)
            ),
            None,
        )
        if host is not None:
            host.engagements.append(role)
        else:
            positions.append(Position(role, span, key))

    # Finally attach explicitly labelled projects/engagements. Doing this in a
    # second pass makes the result independent of whether PROJECTS appears
    # before or after EXPERIENCE in the source document.
    for _, role in ordered:
        if is_employment(role):
            continue
        key = employer_key(role)
        span = period(role)
        same = [p for p in positions if key and p.key == key]
        host = next(
            (p for p in same if _overlaps(p.period, span)),
            same[-1] if same else None,
        )
        if host is not None:
            host.engagements.append(role)
        else:
            standalone.append(role)

    for position in positions:
        position.engagements.sort(
            key=lambda role: _sequence(source_index[id(role)], role)
        )
    positions.sort(key=_recency)
    return positions, standalone


def positions(roles: Any) -> list[dict]:
    """The positions held, most recent first."""
    return [p.lead for p in group(roles)[0]]


def projects(roles: Any) -> list[dict]:
    """Everything that is not a position: nested engagements, then standalone."""
    grouped, standalone = group(roles)
    return [e for p in grouped for e in p.engagements] + standalone


def current_position(roles: Any) -> dict | None:
    """The position held now - never a project delivered inside one.

    A project row carries is_current too, and on a resume whose PROJECTS
    section comes first it is also roles[0], so a naive pick could name
    "Scrum Master AI Agent" as someone's job.
    """
    pool = positions(roles)
    return next((r for r in pool if r.get("is_current")), pool[0] if pool else None)


def experience_years(roles: Any, *, today: date | None = None) -> float | None:
    """Years covered by the positions, with overlapping ranges counted once.

    A plain sum of durations double-counts: two projects dated alongside the
    job they were delivered in added their years on top of it, and the memory
    fact for one ~14-year career read closer to 28.
    """
    now = (today or date.today()).toordinal()
    intervals: list[list[float]] = []
    for position in group(roles)[0]:
        span = position.period
        if span.start is None:
            continue
        end = now if span.end is None or span.end == math.inf else min(span.end, now)
        if end < span.start:
            continue
        intervals.append([span.start, end])
    if not intervals:
        return None
    intervals.sort()
    merged = [intervals[0]]
    for start, end in intervals[1:]:
        if start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return round(sum(end - start for start, end in merged) / 365.2425, 1)


def payload(roles: Any) -> tuple[list[dict], list[dict]]:
    """The grouping as the API serves it: positions carrying their engagements."""
    grouped, standalone = group(roles)
    return (
        [{**p.lead, "engagements": [dict(e) for e in p.engagements]} for p in grouped],
        [dict(r) for r in standalone],
    )
