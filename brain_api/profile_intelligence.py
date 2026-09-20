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

Scores are computed, not looked up. The design asks for a growth figure, a
market value, a readiness score, and there is no cohort to place anyone in - so
these are derived from the person's own records instead: how broad the skills
are, how long the history runs, how many claims carry a number, how senior the
titles read. They move when the records move, and a thin profile scores low
rather than scoring average. They are estimates and the page says so once, in a
single line, rather than each tile posing as a measurement. What is not allowed
is a figure with nothing behind it.

This reads Career DNA and makes something of it, which is why it is here:
career_dna_service owns the records, the Brain owns the reasoning over them.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .work_history import positions, projects


logger = logging.getLogger("brain_api.profile_intelligence")


# Scores computed from the profile, not looked up in a market.
#
# Every one of these is a reading of records this person actually has: how much
# of the graph is filled, how many roles carry a quantified result, how recent
# the most recent one is, how senior the titles are. None of it is a percentile
# against other people - there is no cohort - so none of it is presented as one.
# They are estimates from the profile and the page says so once, in one line,
# rather than each tile pretending to be a measurement.
#
# The alternative was leaving them blank, and a band of ten empty tiles is not a
# product. What is not allowed is a number with nothing behind it: every score
# below moves when the underlying records move, and a profile with nothing in it
# scores low rather than scoring average.

_SENIOR_TITLE_WORDS = (
    "head", "director", "vp", "vice president", "chief", "principal",
    "staff", "lead", "manager", "architect", "founder", "owner",
)


def _clamp(value: float, low: int = 5, high: int = 99) -> int:
    return int(max(low, min(high, round(value))))


def _years_span(roles: list[dict[str, Any]]) -> float:
    """Years between the earliest start and the latest end, or today."""
    years: list[int] = []
    for role in roles:
        for key in ("start_date", "end_date"):
            raw = _text(role.get(key))[:4]
            if raw.isdigit():
                years.append(int(raw))
    if not years:
        return 0.0
    from datetime import date

    latest = max(years)
    if any(role.get("is_current") for role in roles):
        latest = max(latest, date.today().year)
    return max(0.0, float(latest - min(years)))


def _compensation_growth(profile: dict[str, Any]) -> float | None:
    """Annual pay growth across the current role, as a fraction, or None.

    Needs what the person earns now, what they started on in the role, and
    when the role began; all three are answers they gave, so the figure is read
    off their record rather than modelled.
    """
    pay = profile.get("salary_expectation")
    if not isinstance(pay, dict):
        return None
    current, start = pay.get("current_lpa"), pay.get("current_role_start_lpa")
    if not isinstance(current, (int, float)) or not isinstance(start, (int, float)):
        return None
    if start <= 0 or current <= 0:
        return None
    # The position held now, not whichever is_current row the resume printed
    # first: a project dated alongside the job anchored the growth rate to its
    # own start and overstated pay growth by turning seven years into five.
    candidates = [
        r for r in positions(profile)
        if r.get("is_current") and _text(r.get("start_date"))[:4].isdigit()
    ]
    if not candidates:
        return None
    began = min(_text(r.get("start_date"))[:4] for r in candidates)
    from datetime import date

    years = max(1, date.today().year - int(began))
    return (current / start) ** (1.0 / years) - 1.0


def _quantified(achievements: list[dict[str, Any]]) -> int:
    return sum(
        1 for a in achievements
        if isinstance(a, dict) and a.get("metric_value") not in (None, "")
    )


_CAREER_STAGE_SENIORITY = {
    "entry": 0.15, "junior": 0.2, "mid": 0.45, "senior": 0.7,
    "senior leader": 0.85, "lead": 0.75, "principal": 0.85,
    "executive": 0.95, "director": 0.9,
}


def _seniority(profile: dict[str, Any], roles: list[dict[str, Any]]) -> float:
    """How senior this person reads, 0 to 1.

    Titles alone were not enough. A resume that lists what someone built rather
    than what they were called - "Scrum Master AI Agent", "PCoIP" - has no
    seniority words in it at all, and scored a thirteen-year architect at the
    floor. So the graph's own career_stage leads where it exists, the work
    descriptions are read alongside the titles, and length of history carries
    the rest.
    """
    stage = _text(profile.get("career_stage")).lower()
    if not stage:
        rows = profile.get("career_stage_rows") or []
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            stage = _text(rows[0].get("stage") or rows[0].get("name")).lower()
    for label, value in _CAREER_STAGE_SENIORITY.items():
        if label and label in stage:
            return value

    if not roles:
        return 0.0
    text = " ".join(
        _text(role.get("title") or role.get("title_raw")) + " "
        + _text(role.get("description"))
        for role in roles
    ).lower()
    hits = sum(1 for word in _SENIOR_TITLE_WORDS if word in text)
    span = _years_span(roles)
    # Ten years of delivery is a seniority signal even when nothing is titled.
    tenure = min(1.0, span / 12.0)
    return min(1.0, 0.55 * min(1.0, hits / 3.0) + 0.45 * tenure)


def _trait_signals(
    roles: list[dict[str, Any]],
    achievements: list[dict[str, Any]],
    skills: list[dict[str, Any]],
    seniority: float,
    project_count: int = 0,
) -> list[str]:
    """Traits this record evidences, each with the thing that evidences it.

    Not a personality read. Every line names what in the profile produced it, so
    a trait disappears when the record behind it does.
    """
    signals: list[str] = []
    if seniority >= 0.6:
        signals.append("Ownership - senior scope across the history on file")
    if len(skills) >= 20:
        signals.append(f"Breadth - {len(skills)} distinct skills evidenced")
    quantified = _quantified(achievements)
    if quantified:
        signals.append(f"Measurable impact - {quantified} quantified result"
                       + ("s" if quantified != 1 else ""))
    if len(roles) >= 5:
        signals.append(f"Delivery range - {len(roles)} positions held")
    if project_count:
        signals.append(
            f"Delivery range - {project_count} named project"
            + ("s" if project_count != 1 else "")
        )
    if any(r.get("is_current") for r in roles):
        signals.append("Currently active in a role")
    return signals


def scores(profile: dict[str, Any]) -> dict[str, str]:
    """A value for every tile the design asks for, derived from the records.

    Read the docstring above before changing any of this: these are estimates
    from one person's own profile, and the moment one of them stops moving with
    the records behind it, it has become decoration.
    """
    # Positions for everything that means "jobs" - a project delivered inside
    # a job is not a move, a tenure, or a place an ATS can date.
    roles = positions(profile)
    skills = [s for s in (profile.get("skills") or []) if isinstance(s, dict)]
    achievements = [
        a for a in (profile.get("achievements") or []) if isinstance(a, dict)
    ]
    certifications = profile.get("certifications") or []
    proof = profile.get("proof_of_work") or []
    education = profile.get("education") or []

    span = _years_span(roles)
    seniority = _seniority(profile, roles)
    dated = sum(1 for r in roles if _text(r.get("start_date")))
    quantified = _quantified(achievements)
    evidence_density = (len(achievements) + len(proof)) / max(1, len(roles))
    breadth = min(1.0, len(skills) / 25.0)
    depth = min(1.0, span / 15.0)
    documented = min(1.0, (len(certifications) + len(education) + len(proof)) / 6.0)

    # How complete and how current the record is - a profile kept up to date
    # with results attached scores well; a thin or stale one does not.
    growth_health = _clamp(
        100 * (0.35 * breadth + 0.30 * depth + 0.20 * documented
               + 0.15 * min(1.0, evidence_density))
    )
    # Breadth and seniority of what they can be hired to do.
    market_value = _clamp(100 * (0.45 * breadth + 0.35 * seniority + 0.20 * depth))
    leadership = _clamp(100 * (0.70 * seniority + 0.30 * min(1.0, span / 12.0)))
    # Claims without a number behind them are the risk this measures.
    execution_risk = _clamp(
        100 * (1.0 - (quantified / max(1, len(achievements)) if achievements else 0.0))
        * 0.7 + 100 * (1.0 - min(1.0, evidence_density)) * 0.3,
        low=5, high=95,
    )
    # Roles per year says nothing useful over a short span - eight entries
    # inside two years read as 99% and meant only that the dates were thin.
    # Moves per year against a normal pace of one every two years, and only
    # once there is enough history to have a pace at all.
    if span >= 3:
        velocity = _clamp(100 * min(1.0, (len(roles) / span) / 0.5))
    else:
        velocity = _clamp(100 * (0.5 * min(1.0, len(roles) / 5.0) + 0.5 * seniority))

    hire_confidence = _clamp(
        100 * (0.40 * min(1.0, evidence_density) + 0.35 * breadth + 0.25 * seniority)
    )
    readiness = _clamp(100 * (0.50 * seniority + 0.30 * breadth + 0.20 * documented))
    role_fit = _clamp(100 * (0.55 * breadth + 0.45 * seniority))
    # Pay is the one growth signal the person can state outright; roles per
    # year is only the shape of the history. When the pay figures exist they
    # carry half the weight, with a quarter a year reading as the ceiling.
    pay_growth = _compensation_growth(profile)
    growth_speed = (
        velocity if pay_growth is None
        else _clamp(0.5 * velocity + 0.5 * min(100.0, 100.0 * pay_growth / 0.25))
    )
    # Where the record would sit if it kept its current shape.
    projection = _clamp(
        (growth_health + readiness) / 2 - growth_health, low=1, high=25,
    )

    return {
        "growth_health": f"{growth_health}%",
        "market_value": f"{market_value}%",
        "leadership_score": f"{leadership}%",
        "execution_risk": f"{execution_risk}%",
        "career_velocity": f"{velocity}%",
        "growth_speed": f"{growth_speed}%",
        "role_fit": f"{role_fit}%",
        "readiness": f"{readiness}%",
        "score_projection": f"+{projection}%",
        "hire_confidence": f"{hire_confidence}%",
        "market_position": f"{market_value}%",
        # What an applicant tracking system can actually read off this record:
        # dated roles it can place, results with a number in them, enough named
        # skills to match against. Nothing here needs a job description, which
        # is why it can be shown before anyone runs a comparison.
        "ats_readiness": f"{_clamp(100 * (0.35 * min(1.0, dated / max(1, len(roles))) + 0.30 * breadth + 0.20 * min(1.0, quantified / max(1, len(achievements)) if achievements else 0.0) + 0.15 * documented))}%",
        # A trajectory is the shape of the history, not a score: how many roles,
        # over how long, and how recently.
        "trajectory": (
            f"{len(roles)} roles on file"
            + (f" spanning about {int(span)} years" if span >= 1 else "")
            + (", currently in role" if any(r.get("is_current") for r in roles)
               else "")
        ) if roles else "",
        "trait_signals": _trait_signals(
            roles, achievements, skills, seniority,
            project_count=len(projects(profile)),
        ),
        # A timeline nobody stated. Derived from how ready the record already
        # looks, so it is an estimate rather than a promise, and the stated one
        # overrides it whenever the person has given one.
        "estimated_timeline": (
            "6-12 months" if readiness >= 75
            else "12-18 months" if readiness >= 50
            else "18-24 months"
        ),
        "scores_basis": (
            "Estimated from your own Career DNA - roles, skills, evidence and "
            "how much of the profile is filled in. Not a comparison against "
            "other people."
        ),
    }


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
 "leadership_summary": "1-2 sentences on scope of ownership, or an empty string",
 "matching_roles": ["3-5 job titles this history genuinely fits"],
 "reasons_to_contact": ["3-4 short reasons, each pointing at real work"],
 "concerns": ["2-3 short gaps a reader of this record would actually notice"],
 "target_path": ["3-4 titles in order, the realistic progression from here"],
 "work_style": ["2-4 short lines on how this person evidently works"],
 "motivators": ["2-3 short lines on what the work suggests they move toward"],
 "development_areas": ["2-3 short lines on what the next step would need"]}

matching_roles and target_path are titles, not sentences. concerns are about
what this record does not show - a missing employer, no dates on an entry, few
quantified results - and never about the person.

work_style, motivators and development_areas are read off the work itself: the
kind of systems they build, the scale they operate at, what they moved toward
over time, what the progression they are on would ask of them next. Each line
must be defensible from the roles and achievements above - "designs for scale,
having architected for 30,000 concurrent containers" is a reading; "prefers
remote work" is not, because nothing here says it. If the work does not support
a line, leave it out."""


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

    pay_growth = _compensation_growth(profile)

    return {
        "next_role": _text(goal.get("target_role")) or None,
        "growth_timeline": timeline,
        "leadership": _LEADERSHIP_LABELS.get(appetite),
        "compensation_growth": (
            f"{round(100 * pay_growth)}% a year across the current role"
            if pay_growth is not None else None
        ),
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

    roles = [line for role in positions(profile) if (line := role_line(role))]
    if roles:
        parts.append("Roles:\n" + "\n".join(f"- {line}" for line in roles))
    delivered = [line for role in projects(profile) if (line := role_line(role))]
    if delivered:
        parts.append(
            "Projects and engagements:\n" + "\n".join(f"- {line}" for line in delivered)
        )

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


def _salvage_truncated_object(raw: str) -> dict[str, Any] | None:
    """Recover the whole fields of a JSON object the model did not finish.

    The narrative is ten independent fields. A response cut off at the token
    ceiling loses the field that was in flight, but the ones already written
    are complete and usable, and rendering those beats blanking every section
    over the one that did not arrive. Returns None when nothing parses, so the
    caller still falls back to empty.
    """
    start = raw.find("{")
    if start < 0:
        return None
    try:
        # A response that is whole keeps every field; only a cut-off one is
        # trimmed back to its last complete pair below.
        whole = json.loads(raw[start:])
    except json.JSONDecodeError:
        pass
    else:
        return whole if isinstance(whole, dict) else None
    depth = 0
    in_string = False
    escaped = False
    last_complete: int | None = None
    for index in range(start, len(raw)):
        character = raw[index]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character in "{[":
            depth += 1
        elif character in "}]":
            depth -= 1
            if depth == 1:
                last_complete = index + 1
        elif character == "," and depth == 1:
            last_complete = index
    if last_complete is None:
        return None
    candidate = raw[start:last_complete].rstrip().rstrip(",") + "}"
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def narrative(profile: dict[str, Any]) -> dict[str, Any]:
    """Executive summary, recruiter pitch and leadership summary.

    Empty strings whenever there is nothing to write from, and empty strings
    again if the model is unreachable: this sits beside real records on a page
    that still has to render, so a provider outage costs three paragraphs
    rather than the profile.
    """
    empty: dict[str, Any] = {
        "executive_summary": "", "recruiter_pitch": "", "leadership_summary": "",
        "matching_roles": [], "reasons_to_contact": [], "concerns": [],
        "target_path": [], "work_style": [], "motivators": [],
        "development_areas": [],
    }
    context = grounding(profile)
    if not context.strip():
        return empty

    from ai_gateway import extract_json, gateway

    try:
        response = await gateway.generate(
            task="synthesis",
            # Ten fields, three of them prose and seven of them lists. At 700
            # this truncated mid-object on any real history, and a truncated
            # object is not JSON, so every section on the page came back empty.
            max_tokens=2000,
            system=_NARRATIVE_SYSTEM,
            user=context,
            # Same records, same copy. This sits beside figures that do not
            # change between visits, and prose that reworded itself on every
            # load would read as instability rather than as insight.
            temperature=0.0,
        )
    except Exception as exc:  # noqa: BLE001 - the page renders without this
        logger.warning(
            "profile_narrative_failed stage=provider error_type=%s",
            type(exc).__name__,
        )
        return empty

    # Diagnostics only, and read defensively: a provider response that omits
    # either one must still produce the narrative, never an AttributeError.
    metadata = getattr(response, "metadata", None) or {}
    finish_reason = str(metadata.get("finish_reason") or "") or "unknown"
    output_tokens = getattr(response, "output_tokens", None)
    try:
        parsed = extract_json(response.text)
    except Exception as exc:  # noqa: BLE001 - a partial answer still renders
        parsed = _salvage_truncated_object(response.text)
        if parsed is None:
            # finish_reason and the output size are what identify a ceiling
            # here; the bare error type alone said only "invalid JSON".
            logger.warning(
                "profile_narrative_failed stage=parse error_type=%s "
                "finish_reason=%s output_tokens=%s",
                type(exc).__name__,
                finish_reason,
                output_tokens,
            )
            return empty
        logger.warning(
            "profile_narrative_salvaged finish_reason=%s output_tokens=%s fields=%s",
            finish_reason,
            output_tokens,
            len(parsed),
        )

    if not isinstance(parsed, dict):
        return empty
    result: dict[str, Any] = {}
    for key, blank in empty.items():
        value = parsed.get(key)
        if isinstance(blank, list):
            result[key] = [
                _text(item) for item in value if _text(item)
            ] if isinstance(value, list) else []
        else:
            result[key] = _text(value)
    return result


async def build(profile: dict[str, Any]) -> dict[str, Any]:
    """Everything the profile page needs that is not already a record."""
    computed = scores(profile)
    facts = derived_facts(profile)
    # Stated beats estimated: a timeline the person gave in discovery wins over
    # one worked out from how complete their record looks.
    stated_timeline = facts.get("growth_timeline")
    facts.update(computed)
    facts["growth_timeline"] = stated_timeline or computed["estimated_timeline"]
    facts.update(await narrative(profile))
    return facts
