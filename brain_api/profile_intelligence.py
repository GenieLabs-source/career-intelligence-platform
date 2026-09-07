"""What the Professional Profile shows that is not a record on its own.

The comp asks for an executive read of a person: what a hiring manager would
take from them, how a recruiter would pitch them, where their leadership sits,
what they are most likely to do next. None of that is a field in the graph, and
none of it is a number anyone can honestly invent either - the comp's own
figures are demo data, and a percentile over a population of one is not a
measurement.

So this draws a hard line down the middle.

Derived facts are read straight from what the person already told us. A target
role is a target role because they said so in discovery; a growth timeline is
the number of months they gave. No model is involved and nothing is estimated,
so a field nobody has answered comes back empty rather than guessed.

Narrative is written by a model, but only from records already in the profile -
the roles, the achievements, the goals. It is reporting, not assessment. Asked
about someone with no roles on file it returns nothing, because the alternative
is a model describing a career it has not been shown.

Anything needing a peer cohort or market data - a growth percentile, a market
value, a readiness score - is absent from this module deliberately, and named in
``UNSCOREABLE`` so the page can draw the label with no value rather than having
to know on its own which questions we cannot answer.

This reads Career DNA and makes something of it, which is why it is here:
career_dna_service owns the records, the Brain owns the reasoning over them.
"""

from __future__ import annotations

import logging
from typing import Any


logger = logging.getLogger("brain_api.profile_intelligence")


# The comp's figures that need a population to sit in. Named rather than
# silently missing, so the page renders the label and leaves it blank instead of
# dropping a section the design calls for.
UNSCOREABLE = (
    "growth_health",
    "market_value",
    "execution_risk",
    "career_velocity",
    "growth_speed",
    "role_fit",
    "readiness",
    "score_projection",
    "hire_confidence",
    "market_position",
)

_LEADERSHIP_LABELS = {
    "ic": "Individual contributor",
    "manager": "Manager",
    "executive": "Executive",
    "flexible": "Flexible",
}

_NARRATIVE_SYSTEM = """You write short, factual profile copy for a career platform.

You are given one person's Career DNA: roles they have held, achievements they
have evidenced, skills, and goals they stated in conversation. Write about that
person, using only what you are given.

Rules:
- Never state a fact that is not in the input. No invented employers, metrics,
  durations, or seniority.
- No scores, percentages, percentiles or rankings. You have no population to
  compare this person against and must not imply that you do.
- Name the real specifics - the actual employer, the actual result - rather than
  writing around them.
- If the input does not support a section, return an empty string for it. An
  empty section is correct. A padded one is not.
- Plain prose. No markdown, no bullet characters, no headings.

Return JSON only:
{"executive_summary": "2-3 sentences: what they do and what they are known for",
 "recruiter_pitch": "2-3 sentences: why a recruiter would reach out",
 "leadership_summary": "1-2 sentences on scope of ownership, or an empty string"}"""


def _text(value: Any) -> str:
    return str(value or "").strip()


def _first(rows: Any) -> dict[str, Any]:
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        return rows[0]
    return {}


def derived_facts(profile: dict[str, Any]) -> dict[str, Any]:
    """The comp's fields that are already answers somebody gave us.

    Read, not estimated. Each one is absent rather than guessed when the person
    has not said it, which is why they are separated from the narrative below:
    these cannot be wrong unless the person was.
    """
    goal = _first(profile.get("goals"))
    style = _first(profile.get("work_style"))

    months = goal.get("target_timeline_months")
    timeline = f"{months} months" if isinstance(months, int) and months > 0 else None

    appetite = _text(style.get("leadership_appetite")).lower()

    return {
        "next_role": _text(goal.get("target_role")) or None,
        "growth_timeline": timeline,
        "leadership": _LEADERSHIP_LABELS.get(appetite),
        "unscoreable": list(UNSCOREABLE),
    }


def grounding(profile: dict[str, Any]) -> str:
    """The records the narrative may draw on, and nothing else.

    Built here rather than handing over the whole profile, so the model cannot
    reach a field we did not mean to expose it to and cannot mistake a stored
    score for a fact about the person.
    """
    parts: list[str] = []

    def role_line(role: dict[str, Any]) -> str:
        title = _text(role.get("title") or role.get("title_raw"))
        employer = _text(role.get("employer") or role.get("company"))
        span = " to ".join(
            piece for piece in (
                _text(role.get("start_date")), _text(role.get("end_date")),
            ) if piece
        )
        return " - ".join(piece for piece in (title, employer, span) if piece)

    roles = [
        line for role in (profile.get("roles") or [])
        if isinstance(role, dict) and (line := role_line(role))
    ]
    if roles:
        parts.append("Roles:\n" + "\n".join(f"- {line}" for line in roles))

    achievements = [
        _text(item.get("description"))
        for item in (profile.get("achievements") or [])
        if isinstance(item, dict) and _text(item.get("description"))
    ]
    if achievements:
        parts.append("Achievements:\n" + "\n".join(f"- {a}" for a in achievements))

    skills = [
        _text(item.get("name") or item.get("display_name"))
        for item in (profile.get("skills") or [])
        if isinstance(item, dict) and _text(item.get("name") or item.get("display_name"))
    ]
    if skills:
        parts.append("Skills: " + ", ".join(skills))

    targets = [
        _text(item.get("target_role"))
        for item in (profile.get("goals") or [])
        if isinstance(item, dict) and _text(item.get("target_role"))
    ]
    if targets:
        parts.append("Stated target role: " + ", ".join(targets))

    return "\n\n".join(parts)


async def narrative(profile: dict[str, Any]) -> dict[str, str]:
    """Executive summary, recruiter pitch and leadership summary.

    Empty strings whenever there is nothing to write from, and empty strings
    again if the model is unreachable: this sits beside real records on a page
    that still has to render, so a provider outage costs three paragraphs
    rather than the profile.
    """
    empty = {"executive_summary": "", "recruiter_pitch": "", "leadership_summary": ""}
    context = grounding(profile)
    if not context.strip():
        return empty

    from ai_gateway import extract_json, gateway

    try:
        response = await gateway.generate(
            task="synthesis",
            max_tokens=700,
            system=_NARRATIVE_SYSTEM,
            user=context,
            # Same records, same copy. This sits beside figures that do not
            # change between visits, and prose that reworded itself on every
            # load would read as instability rather than as insight.
            temperature=0.0,
        )
        parsed = extract_json(response.text)
    except Exception as exc:  # noqa: BLE001 - the page renders without this
        logger.warning("profile_narrative_failed error_type=%s", type(exc).__name__)
        return empty

    if not isinstance(parsed, dict):
        return empty
    return {key: _text(parsed.get(key)) for key in empty}


async def build(profile: dict[str, Any]) -> dict[str, Any]:
    """Everything the profile page needs that is not already a record."""
    facts = derived_facts(profile)
    facts.update(await narrative(profile))
    return facts
