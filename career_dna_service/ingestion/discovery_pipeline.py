"""
Pipeline 2 — Discovery Chat
AI-driven conversation that enriches Career DNA beyond what the resume contains.
Surfaces: goals, motivators, risk tolerance, work style, constraints, hidden strengths.

Flow:
  1. POST /career-dna/discovery/start  → creates session, returns first question
  2. POST /career-dna/discovery/message → user answers, Brain extracts + asks next
  3. POST /career-dna/discovery/complete → closes session, writes all to Neo4j + Postgres
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import math
import os
import re as _re
import time
import unicodedata
import uuid
from typing import Any, Callable, NamedTuple

import redis.asyncio as aioredis

from ai_gateway import ProviderResponseError, extract_json, gateway
from memory import episodic as episodic_memory
from memory import semantic as semantic_memory

from ..graph.neo4j_client import run_query, run_write_batch

logger = logging.getLogger(__name__)

# ── Conversation config ───────────────────────────────────────────────────────

MAX_TURNS = 12  # max questions per session
# Opening + two warm-up questions + four deeper questions must be answered
# before the provider may end the conversation.  ``turn_count`` includes the
# opening assistant question, so eight turns represents seven user answers.
MIN_TURNS = 8

# A resume-shaped interview. The coach used to ask a flat twelve questions
# whatever the resume held, so someone with six roles got the same interview as
# someone with one and the Career DNA had nothing role-specific to read. The
# budget is derived from what the resume actually contains, and each question is
# aimed at a Career DNA field that is still empty, so the interview goes where
# the data is missing instead of following a fixed script.
MAX_PLANNED_TURNS = 25  # ceiling on one onboarding interview

# Every populated fact needs a matching evidence entry carrying a verbatim
# quote, so the extraction reply grows with the length of the conversation. A
# flat 2048 was set when an interview was twelve turns. A resume-shaped one runs
# to twenty-five, and the reply was being cut off mid-JSON and failing to parse,
# which reached the person as a Career DNA that could not be built at all.
_EXTRACTION_TOKENS_BASE = 2048
_EXTRACTION_TOKENS_PER_INTERACTION = 320
_EXTRACTION_TOKENS_CEILING = 16384
_QUESTIONS_PER_ROLE = 3
_QUESTIONS_PER_SECTION = 3
_WARM_UP_TURNS = 3  # one opening question, then two warm-ups

_PLAN_SECTION_SOURCES = (
    ("education", "education"),
    ("skills", "skills and how they were built"),
    ("certifications", "certifications"),
    ("achievements", "achievements"),
    ("additional_evidence", "projects and other evidence"),
)

# The Career DNA fields discovery is responsible for filling.
_PLAN_GAP_FIELDS = (
    ("goals", "career goals and target role"),
    ("motivators", "what energises them and what drains them"),
    ("work_style", "how they prefer to work"),
    ("constraints", "location, notice period and hard constraints"),
    ("risk_tolerance", "appetite for risk"),
    ("hidden_strengths", "strengths their resume cannot show"),
    ("defining_stories", "a defining experience"),
)



class _RequiredTarget(NamedTuple):
    kind: str
    focus: str
    gap: str
    first: bool
    needed: Callable[[dict[str, Any]], bool]

    def planned(self) -> dict[str, str]:
        """The turn as the plan stores it: what to ask, not when or whether."""
        return {"kind": self.kind, "focus": self.focus, "gap": self.gap}


def _profile_states_target_role(profile: dict[str, Any]) -> bool:
    """A named target role, or a recorded 'undecided' from an earlier session."""
    return any(
        isinstance(goal, dict)
        and (
            _contains_discovery_information(goal.get("target_role"))
            or goal.get("direction_status") == "undecided"
        )
        for goal in (profile.get("goals") or [])
    )


def _profile_states_current_pay(profile: dict[str, Any]) -> bool:
    pay = profile.get("salary_expectation")
    return isinstance(pay, dict) and pay.get("current_lpa") is not None


# Questions the interview must ask whatever the resume holds, each as one
# planned turn with its own instruction. The target role opens the deep dive
# because every downstream metric hangs off it; pay closes it, once the
# conversation has earned the question. Neither is asked when the profile
# already holds the answer.
_REQUIRED_TARGETS = (
    _RequiredTarget(
        kind="goal",
        focus="the role they want next and roughly when",
        gap="career goals and target role",
        first=True,
        needed=lambda profile: not _profile_states_target_role(profile),
    ),
    _RequiredTarget(
        kind="compensation",
        focus="what they earn now and what they started on in their current role",
        gap="current pay and pay at the start of the current role",
        first=False,
        needed=lambda profile: not _profile_states_current_pay(profile),
    ),
)
_REQUIRED_KINDS = frozenset(target.kind for target in _REQUIRED_TARGETS)

# How the coach is told to aim each kind of planned turn.
_TARGET_FOCUS = {
    "role": (
        "their time as {focus}. Ask about that role specifically, not about "
        "their career in general."
    ),
    "section": "their {focus}.",
    "goal": (
        "{focus}. Ask it plainly, as a mentor would: what role or kind of work "
        "they want to move into next, and on what timeline. If they are "
        "undecided, accept that and ask which two or three directions they are "
        "weighing, so the answer still names a direction."
    ),
    "compensation": (
        "{focus}. Ask for rough annual figures in lakhs, naming their current "
        "employer, and say it stays private and only sharpens their growth and "
        "market read. If they would rather not say, accept it and move on."
    ),
}

_EXTRACTION_READY_MARKER = '{"extraction_ready": true}'
# A reply that is nothing but the readiness marker leaves no text to show. The
# interview would end on a blank bubble with no visible way forward, so the
# closing turn always carries a message of its own.
_EXTRACTION_READY_CLOSING_MESSAGE = (
    "Thanks — that's everything I need. Let me build your Career DNA."
)

_WARM_GREETING_CUES = (
    "hi",
    "hello",
    "welcome",
    "glad you're here",
    "glad you are here",
    "great to meet",
    "nice to meet",
)
_DEEP_QUESTION_CUES = (
    "achievement",
    "accomplishment",
    "impact",
    "metric",
    "quantif",
    "personally",
    "percentage",
    "result",
    "outcome",
    "revenue",
    "reduced",
    "increased",
)
_GROUNDING_STOP_WORDS = {
    "about",
    "after",
    "again",
    "also",
    "been",
    "being",
    "career",
    "company",
    "current",
    "education",
    "from",
    "have",
    "into",
    "most",
    "person",
    "resume",
    "role",
    "skills",
    "their",
    "they",
    "this",
    "with",
    "work",
}

DISCOVERY_SYSTEM = """You are the Job Genie Career Discovery Coach — warm, perceptive, and direct.
Your job is to have a natural conversation that surfaces what a resume cannot show:
career goals, risk tolerance, motivation drivers, work-life preferences, hidden strengths,
real reasons for past role changes, and what the person truly wants next.

Conversation arc — follow this shape, do not jump straight to depth:
1. OPEN: greet them by first name if you know it, in one short sentence. If their
   resume is on file, show you have actually read it by naming their current or
   most recent role and employer. Then ask ONE easy opening question.
2. WARM UP: one or two light, low-pressure questions — how they are finding their
   current role, what a good week looks like. Do not interrogate yet. The point is
   to make them comfortable and get them talking.
3. GO DEEPER: from roughly the third exchange, work through the topic areas below,
   anchored in specifics from their resume. Name the actual role, employer, or
   achievement you are asking about rather than asking in the abstract. Follow the
   thread they open rather than marching through a list.

Rules:
- Ask ONE question at a time. Never multiple questions in one message.
- Questions should feel like a great mentor asking — not a form.
- Never ask something their resume already answers. Ask what it cannot show:
  why they moved, what they would do differently, what they are known for.
- Prefer a specific question over a generic one. "You led a 30-person marketing
  org at BlueVerse — what part of that did you most want to keep?" beats
  "Tell me about your most impactful accomplishment."
- After each answer, acknowledge it briefly (1 sentence), then ask the next question.
- If an answer is short, empty, or dismissive, do not repeat the same question in
  other words. Change angle, make it easier, or offer a concrete example from
  their resume to react to.
- Adapt based on what they say. If they reveal something interesting, dig deeper.
- Do not end the conversation until the current-turn policy explicitly permits it.
- Before ending, explore at least four deeper, resume-grounded answers after the
  opening and two warm-up questions.
- When you have enough to produce a rich profile (goals, motivators, work style, constraints),
  output EXACTLY this JSON on a new line (no markdown fences):
  {"extraction_ready": true}
  Otherwise never output JSON.

Topic areas to cover (not necessarily in this order):
1. Current situation — what they're doing and how they feel about it
2. Target — the role or kind of work they want next, roughly when, and why
3. Motivators — what energises them at work
4. Risk tolerance — stability vs opportunity trade-off
5. Work style — solo vs team, structured vs ambiguous, pace preference
6. Constraints — location, family, salary floor, industry preferences
7. Hidden strengths — what they're known for that doesn't show on their resume
8. Defining moment — one experience that shaped how they work
9. Compensation — what they earn now and what they started on in their current
   role, in lakhs a year, only if they are comfortable saying"""

EXTRACTION_SYSTEM = """Extract structured career intelligence from this discovery conversation.
Return valid JSON only, no markdown fences.

Only extract facts supported by the ACCEPTED discovery interactions supplied in
the transcript. Every non-null, non-empty career fact must have one evidence
entry containing that interaction's exact ID and a verbatim, case-sensitive
quote copied from its USER_ANSWER. Do not cite background context, assistant
text, an unknown interaction, or a paraphrase. For list values, cite every item
separately using its zero-based path. Confidence is model metadata and does not
need evidence.

The fact value must also be recoverable from its quote. Copy string and list
values from the user's wording. An integer's digits must be explicitly present.
Compensation is recorded in lakhs a year, so "12 lakhs" supports 12 and
nothing else.
A boolean may be used only when its quote contains an unambiguous literal
yes/true for true or no/false for false. Emit booleans as the unquoted JSON
literals true or false, never as strings.

Enum values are chosen, not copied: pick the option the user's own phrasing
stands for, and quote that phrasing (for example "a fair amount of ambiguity"
supports "ambiguous", and "small team" supports "small_team").

hidden_strengths and defining_story are summaries, and are the only facts you
may put in your own words. Quote the passage of the user's answer your summary
is drawn from. Every other fact must be omitted when it would require a synonym,
conversion, or other inference the server cannot verify.

When you do not have a fact, omit its key entirely rather than sending a
placeholder. Apart from the two integer-or-null fields, a key that is present
must carry a real value of its declared type.

Schema:
{
  "goals": {
    "target_role": "string",
    "direction_status": "decided" | "undecided",
    "target_timeline_months": integer or null,
    "target_industries": ["string"],
    "target_companies": ["string"],
    "target_locations": ["string"],
    "salary_floor_inr": integer or null,
    "salary_floor_usd": integer or null
  },
  "motivators": {
    "primary": ["string — top 3 things that energise them"],
    "drains": ["string — things that drain them"],
    "mission_driven": boolean,
    "growth_vs_stability": "growth" | "stability" | "balanced"
  },
  "work_style": {
    "collaboration": "solo" | "small_team" | "large_team" | "mixed",
    "structure": "high_structure" | "ambiguous" | "mixed",
    "pace": "fast" | "steady" | "flexible",
    "leadership_appetite": "ic" | "manager" | "executive" | "flexible",
    "remote_preference": "remote" | "hybrid" | "onsite" | "flexible"
  },
  "risk_tolerance": "low" | "medium" | "high",
  "constraints": {
    "location_locked": boolean,
    "locations": ["string"],
    "open_to_relocation": boolean,
    "notice_period_days": integer or null,
    "industry_exclusions": ["string"]
  },
  "compensation": {
    "current_lpa": integer or null,
    "current_role_start_lpa": integer or null
  },
  "hidden_strengths": ["string — things not on resume"],
  "defining_story": "string — one key experience that shaped how they work",
  "evidence": {
    "goals.target_role": {
      "source_interaction_id": "exact accepted interaction ID",
      "quote": "exact substring copied from that USER_ANSWER"
    },
    "goals.target_industries[0]": {
      "source_interaction_id": "exact accepted interaction ID",
      "quote": "exact substring copied from that USER_ANSWER"
    },
    "hidden_strengths[0]": {
      "source_interaction_id": "exact accepted interaction ID",
      "quote": "exact substring copied from that USER_ANSWER"
    }
  },
  "confidence": 0.0-1.0
}

The evidence object must contain exactly one entry for every populated career
fact path and no entries for absent, null, or empty facts."""


def _extraction_token_budget(
    accepted_interactions: dict[str, Any] | None,
    *,
    attempt: int = 0,
) -> int:
    """Size the extraction reply to the interview it has to summarise."""
    turns = len(accepted_interactions) if isinstance(accepted_interactions, dict) else 0
    budget = _EXTRACTION_TOKENS_BASE + turns * _EXTRACTION_TOKENS_PER_INTERACTION
    if attempt > 0:
        # A first attempt that was cut off needs more room, not the same room.
        budget *= 2
    return max(_EXTRACTION_TOKENS_BASE, min(_EXTRACTION_TOKENS_CEILING, budget))


def _plan_role_label(role: Any) -> str:
    if not isinstance(role, dict):
        return ""
    title = _safe_label(
        role.get("title") or role.get("title_canonical") or role.get("title_raw")
    )
    company = _safe_label(
        role.get("company") or role.get("employer") or role.get("employer_raw")
    )
    if title and company:
        return f"{title} at {company}"
    return title or company


def _interview_plan_from_profile(profile: dict[str, Any] | None) -> dict[str, Any]:
    """Shape one interview around this resume and this Career DNA's gaps."""
    profile = profile if isinstance(profile, dict) else {}

    # Positions only, most recent first. The graph keeps one row per project
    # a resume lists as well as per job, so read raw the list spent two roles'
    # worth of turns asking about "Offer Fulfillment Automation Booking
    # Domain" as though it were somewhere the person had worked. And it came
    # in resume order, so the pop below - meant to shed the oldest job -
    # actually shed whatever the resume printed last.
    from ..work_history import positions as held_positions

    roles: list[str] = []
    profile_positions = profile.get("positions")
    position_rows = (
        [row for row in profile_positions if isinstance(row, dict)]
        if isinstance(profile_positions, list)
        else held_positions(profile.get("roles") or [])
    )
    for role in position_rows:
        label = _plan_role_label(role)
        if label and label not in roles:
            roles.append(label)
    sections = [
        display
        for key, display in _PLAN_SECTION_SOURCES
        if _contains_discovery_information(profile.get(key))
    ]
    gaps = [
        display
        for key, display in _PLAN_GAP_FIELDS
        if not _contains_discovery_information(profile.get(key))
    ]
    required = [target for target in _REQUIRED_TARGETS if target.needed(profile)]

    def budget() -> int:
        return (
            _WARM_UP_TURNS
            + len(required)
            + len(roles) * _QUESTIONS_PER_ROLE
            + len(sections) * _QUESTIONS_PER_SECTION
        )

    # A long resume cannot be covered in full without turning onboarding into
    # an interrogation, so something has to go. Generic sections go before
    # anyone's actual jobs, and when roles must go too it is the oldest first:
    # recent work carries the most signal for every metric downstream.
    while budget() > MAX_PLANNED_TURNS and len(sections) > 1:
        sections.pop()
    while budget() > MAX_PLANNED_TURNS and len(roles) > 1:
        roles.pop()
    while budget() > MAX_PLANNED_TURNS and sections:
        sections.pop()

    coverage: list[dict[str, str]] = []
    for label in roles:
        for _ in range(_QUESTIONS_PER_ROLE):
            coverage.append({"kind": "role", "focus": label})
    for display in sections:
        for _ in range(_QUESTIONS_PER_SECTION):
            coverage.append({"kind": "section", "focus": display})
    # Cycle the gaps so no single missing field absorbs the whole interview.
    for index, target in enumerate(coverage):
        target["gap"] = gaps[index % len(gaps)] if gaps else ""
    targets = (
        [target.planned() for target in required if target.first]
        + coverage
        + [target.planned() for target in required if not target.first]
    )

    if coverage:
        planned = max(
            MIN_TURNS,
            min(MAX_PLANNED_TURNS, _WARM_UP_TURNS + len(targets)),
        )
    else:
        # Nothing on file to shape the interview around, so keep the flat
        # ceiling this used to have rather than shortening the conversation.
        # The required questions still open and close it.
        planned = MAX_TURNS
    identity = profile.get("identity") if isinstance(profile.get("identity"), dict) else {}
    return {
        "identity_name": _safe_label(identity.get("name"), limit=48),
        "roles": roles,
        "sections": sections,
        "gaps": gaps,
        "targets": targets,
        "planned_questions": planned,
    }


async def _load_interview_plan(
    person_id: str,
    resume_sections: list[str] | None = None,
) -> dict[str, Any]:
    """Read the graph profile and derive this person's interview plan."""
    from ..graph.queries.profile import PersonNotFoundError, get_full_profile

    try:
        profile = await get_full_profile(person_id)
    except PersonNotFoundError:
        profile = {}
    except Exception:
        # A plan is an optimisation over the interview, never a precondition
        # for having one. Degrade to the flat ceiling rather than refusing to
        # start someone's discovery because a profile read failed.
        profile = {}
    plan = _interview_plan_from_profile(profile)
    if plan["roles"] or not resume_sections:
        return plan
    # The graph has no roles yet - a resume still landing, or an ingest that
    # only partly wrote - but the caller can still say what the resume held.
    return _interview_plan_from_profile({
        **profile,
        "roles": [{"title": label} for label in resume_sections],
    })


def _planned_questions(session: dict[str, Any] | None) -> int:
    plan = (session or {}).get("plan")
    planned = plan.get("planned_questions") if isinstance(plan, dict) else None
    return planned if type(planned) is int and planned > 0 else MAX_TURNS


def _plan_target_for_turn(
    plan: dict[str, Any] | None,
    turn: int,
) -> dict[str, str] | None:
    if not isinstance(plan, dict):
        return None
    targets = plan.get("targets")
    if not isinstance(targets, list):
        return None
    index = turn - _WARM_UP_TURNS - 1
    if index < 0 or index >= len(targets):
        return None
    target = targets[index]
    return target if isinstance(target, dict) else None


def _discovery_phase(turn: int) -> str:
    if turn <= 1:
        return "opening"
    if turn <= 3:
        return "warm_up"
    return "deep_dive"


def _turn_instruction(turn: int, plan: dict[str, Any] | None = None) -> str:
    phase = _discovery_phase(turn)
    if phase == "opening":
        return """

CURRENT TURN POLICY — OPENING (mandatory):
- Begin with a warm greeting. Use the person's first name when it is present in
  Known source context.
- Briefly show that you reviewed their background by naming a known current or
  recent role or employer when one is available.
- Ask exactly ONE easy, low-pressure question about how they currently feel
  about their work, studies, or career direction.
- Do NOT ask about an achievement, metric, impact, result, or personal
  contribution yet.
- Return only the conversational greeting and question. Do not emit JSON or an
  extraction-ready marker on this turn."""
    if phase == "warm_up":
        warm_up_number = turn - 1
        return f"""

CURRENT TURN POLICY — WARM-UP {warm_up_number} OF 2 (mandatory):
- Briefly acknowledge the answer, then ask exactly ONE light, low-pressure
  question that helps the person settle into the conversation.
- Good territory is what a good day or week feels like, what gives them energy,
  or what they wish they had more of. Adapt to the answer instead of copying
  these examples.
- Do NOT ask for achievements, metrics, quantified impact, results, or their
  personal contribution yet.
- Return conversational text only. Do not emit JSON or an extraction-ready
  marker on this turn."""

    target = _plan_target_for_turn(plan, turn)
    remaining = 0
    if isinstance(plan, dict) and isinstance(plan.get("targets"), list):
        remaining = len(plan["targets"]) - (turn - _WARM_UP_TURNS)
    covered_everything = target is None and remaining <= 0
    readiness = (
        "You may append the exact extraction-ready marker only if the resume "
        "coverage below is finished and the answers so far give enough evidence "
        "for a rich profile."
        if turn >= MIN_TURNS and covered_everything
        else "Do not emit JSON or the extraction-ready marker yet."
    )
    focus = ""
    if target:
        aim = _TARGET_FOCUS.get(target.get("kind"), _TARGET_FOCUS["section"])
        focus = "\n- COVERAGE TARGET FOR THIS TURN: " + aim.format(
            focus=target["focus"],
        )
        if target.get("gap"):
            focus += (
                f"\n- The Career DNA still has nothing recorded for "
                f"{target['gap']}. Shape the question so a natural answer would "
                "supply it, without asking for it as a form field."
            )
        if remaining > 0:
            focus += (
                f"\n- {remaining} coverage target(s) remain after this one, so "
                "do not wrap the conversation up yet."
            )
    thread_instruction = (
        "Continue the same resume-grounded thread and deepen the immediately "
        "previous answer before changing topics."
        if 5 <= turn <= 7
        else "Follow the strongest thread in the immediately previous answer."
    )
    return f"""

CURRENT TURN POLICY — DEEP DIVE {turn - 3} (mandatory):
- Briefly acknowledge the answer, then ask exactly ONE question.
- Ground the question in a real role, employer, project, or achievement from
  Known source context and connect it to what the person just said.
- Ask for what the resume cannot show: a judgment, motivation, trade-off,
  distinctive contribution, obstacle, or lesson.
- {thread_instruction}{focus}
- {readiness}"""


def _system_for_turn(
    base_system: str,
    turn: int,
    plan: dict[str, Any] | None = None,
) -> str:
    return base_system + _turn_instruction(turn, plan)


def _plan_context(plan: dict[str, Any] | None) -> str:
    """Tell the coach, once, exactly what this resume obliges it to cover."""
    if not isinstance(plan, dict):
        return ""
    roles = plan.get("roles") or []
    sections = plan.get("sections") or []
    targets = plan.get("targets") or []
    if not targets:
        return ""
    lines = ["\n\nRESUME COVERAGE PLAN (you must work through all of it):"]
    for target in targets:
        if target.get("kind") == "goal":
            lines.append(f"- required, asked first: {target['focus']} — 1 question")
    for index, label in enumerate(roles):
        lines.append(f"- exp-{index}: {label} — {_QUESTIONS_PER_ROLE} questions")
    for display in sections:
        lines.append(f"- section: {display} — {_QUESTIONS_PER_SECTION} questions")
    for target in targets:
        if target.get("kind") == "compensation":
            lines.append(f"- required, asked last: {target['focus']} — 1 question")
    lines.append(
        f"Total planned questions: {plan.get('planned_questions', MIN_TURNS)}. "
        "Work from the most recent role backwards. Ask one question at a time "
        "and never signal extraction_ready before this plan is covered."
    )
    return "\n".join(lines)


def _safe_label(value: Any, *, limit: int = 96) -> str:
    if not isinstance(value, str):
        return ""
    compact = " ".join(value.replace("?", ".").split()).strip(" ,.;:-")
    return compact[:limit].strip(" ,.;:-")


def _first_name(onboarding_answers: dict[str, Any]) -> str:
    name = _safe_label(onboarding_answers.get("name"), limit=48)
    return name.split()[0] if name else ""


def _canonical_resume_label(canonical_summary: str) -> str:
    for line in canonical_summary.splitlines():
        stripped = line.strip()
        if stripped.startswith("Current:"):
            return _safe_label(
                stripped.removeprefix("Current:").split(" | ", 1)[0]
            )
    for line in canonical_summary.splitlines():
        stripped = line.strip()
        if stripped.startswith("Past:"):
            first_past_role = (
                stripped.removeprefix("Past:")
                .split(" | ", 1)[0]
                .split(",", 1)[0]
            )
            return _safe_label(first_past_role)
    return ""


def _resume_label(
    onboarding_answers: dict[str, Any],
    canonical_summary: str = "",
) -> str:
    title = _safe_label(onboarding_answers.get("title"))
    company = _safe_label(onboarding_answers.get("company"))
    if title and company:
        return f"{title} at {company}"
    return title or company or _canonical_resume_label(canonical_summary)


def _context_anchors(
    canonical_summary: str,
    onboarding_answers: dict[str, Any],
) -> list[str]:
    anchors: list[str] = []
    for key in ("title", "company"):
        label = _safe_label(onboarding_answers.get(key)).casefold()
        if len(label) >= 3:
            anchors.append(label)

    normalized_summary = "".join(
        character if character.isalnum() else " "
        for character in canonical_summary.casefold()
    )
    for word in normalized_summary.split():
        if (
            len(word) >= 4
            and word not in _GROUNDING_STOP_WORDS
            and word not in anchors
        ):
            anchors.append(word)
    return anchors


def _stage_fallback_message(
    *,
    phase: str,
    turn: int,
    canonical_summary: str,
    onboarding_answers: dict[str, Any],
    user_message: str = "",
    target: dict[str, Any] | None = None,
) -> str:
    first_name = _first_name(onboarding_answers)
    resume_label = _resume_label(onboarding_answers, canonical_summary)
    if phase == "opening":
        greeting = f"Hi {first_name} — welcome." if first_name else "Hi — welcome."
        background = (
            f" I've reviewed your background as {resume_label}, and we'll take "
            "this one step at a time."
            if resume_label
            else " I'm glad you're here, and we'll take this one step at a time."
        )
        return (
            greeting
            + background
            + " To start gently, how are you feeling about where you are in "
            "your career right now?"
        )
    if phase == "warm_up" and turn == 2:
        return (
            "Thanks for sharing that. On a genuinely good day in your work or "
            "studies, what tends to give you the most energy?"
        )
    if phase == "warm_up":
        return (
            "That helps me understand what matters to you. When a week goes "
            "well, what usually made the difference?"
        )

    answer = _safe_label(user_message.replace("?", "."), limit=120)
    if resume_label:
        grounding = f"your {resume_label} background"
    elif canonical_summary:
        grounding = "the role or project described in your resume"
    else:
        grounding = "the role or project behind that example"
    kind = (target or {}).get("kind")
    if kind == "goal":
        question = (
            "what role or kind of work do you want to move into next, and "
            "roughly when?"
        )
    elif kind == "compensation":
        employer = _safe_label(onboarding_answers.get("company")) or "your current employer"
        question = (
            "roughly what do you earn now, and what did you start on when you "
            f"joined {employer}?"
        )
    elif turn == 4:
        question = "what challenge best shows how you approach difficult work?"
    elif turn == 5:
        question = "what did you personally bring that a job title cannot show?"
    elif turn == 6:
        question = "what was the hardest judgment you had to make?"
    elif turn == 7:
        question = "what changed because of your contribution?"
    else:
        question = "what does that experience tell you about the work you should seek next?"
    acknowledgement = f' You mentioned "{answer}".' if answer else ""
    return f"Building on {grounding},{acknowledgement} {question[:1].upper()}{question[1:]}"


def _message_matches_stage(
    message: str,
    *,
    phase: str,
    canonical_summary: str,
    onboarding_answers: dict[str, Any],
    target: dict[str, Any] | None = None,
) -> bool:
    if not message or message.count("?") != 1:
        return False
    lowered = message.casefold()
    if phase == "opening":
        greeting_words = "".join(
            character if character.isalnum() or character == "'" else " "
            for character in lowered
        ).split()
        has_greeting = (
            any(cue in lowered for cue in _WARM_GREETING_CUES[3:])
            or any(cue in greeting_words for cue in _WARM_GREETING_CUES[:3])
        )
        if not has_greeting:
            return False
        first_name = _first_name(onboarding_answers).casefold()
        if first_name and first_name not in lowered:
            return False
        resume_labels = [
            _safe_label(onboarding_answers.get(key)).casefold()
            for key in ("title", "company")
        ]
        canonical_label = _canonical_resume_label(canonical_summary).casefold()
        if canonical_label:
            resume_labels.append(canonical_label)
        resume_labels = [label for label in resume_labels if label]
        if resume_labels and not any(label in lowered for label in resume_labels):
            return False
    if phase in {"opening", "warm_up"}:
        return not any(cue in lowered for cue in _DEEP_QUESTION_CUES)

    if (target or {}).get("kind") in _REQUIRED_KINDS:
        # A required question is about the person's direction or pay, not a
        # line of the resume, so it need not name one.
        return True
    anchors = _context_anchors(canonical_summary, onboarding_answers)
    return not anchors or any(anchor in lowered for anchor in anchors)


def _validated_stage_message(
    message: str,
    *,
    turn: int,
    canonical_summary: str,
    onboarding_answers: dict[str, Any],
    user_message: str = "",
    target: dict[str, Any] | None = None,
) -> str:
    phase = _discovery_phase(turn)
    if _message_matches_stage(
        message,
        phase=phase,
        canonical_summary=canonical_summary,
        onboarding_answers=onboarding_answers,
        target=target,
    ):
        return message
    return _stage_fallback_message(
        phase=phase,
        turn=turn,
        canonical_summary=canonical_summary,
        onboarding_answers=onboarding_answers,
        user_message=user_message,
        target=target,
    )


# ── Durable session state ────────────────────────────────────────────────────

_sessions: dict[str, dict] = {}
_session_locks: dict[str, asyncio.Lock] = {}
_message_tasks: dict[tuple[str, str], asyncio.Task] = {}
_completion_tasks: dict[str, asyncio.Task] = {}


class DiscoveryAnswerStoredError(RuntimeError):
    """The raw answer is durable, but downstream discovery processing failed."""


_start_requests: dict[tuple[str, str], str] = {}
_redis_pool: aioredis.Redis | None = None
_DISCOVERY_REDIS_URL = os.environ.get("REDIS_URL", "").strip()
_SESSION_TTL_SECONDS = 24 * 60 * 60


class DiscoverySessionStoreUnavailable(RuntimeError):
    """The shared discovery-session store could not be reached."""


def _get_redis() -> aioredis.Redis | None:
    global _redis_pool
    if not _DISCOVERY_REDIS_URL:
        return None
    if _redis_pool is None:
        _redis_pool = aioredis.from_url(
            _DISCOVERY_REDIS_URL,
            decode_responses=True,
        )
    return _redis_pool


def _session_key(session_id: str) -> str:
    return f"career-dna:discovery:session:{session_id}"


def _person_session_key(person_id: str) -> str:
    token = hashlib.sha256(person_id.encode()).hexdigest()[:24]
    return f"career-dna:discovery:person:{token}"


def _start_request_key(person_id: str, request_id: str) -> str:
    token = hashlib.sha256(person_id.encode()).hexdigest()[:24]
    return f"career-dna:discovery:start:{token}:{request_id}"


def _person_start_index_key(person_id: str) -> str:
    token = hashlib.sha256(person_id.encode()).hexdigest()[:24]
    return f"career-dna:discovery:start-index:{token}"


async def _get_start_result(
    person_id: str,
    request_id: str | None,
    *,
    expected_identity_epoch: int | None = None,
) -> dict[str, Any] | None:
    if not request_id:
        return None
    redis_client = _get_redis()
    if redis_client is None:
        session_id = _start_requests.get((person_id, request_id))
    else:
        try:
            session_id = await redis_client.get(
                _start_request_key(person_id, request_id)
            )
        except Exception as exc:
            raise DiscoverySessionStoreUnavailable(
                "discovery start replay store is unavailable"
            ) from exc
    if not session_id:
        return None
    session = await _get_session(str(session_id))
    if session is not None and expected_identity_epoch is not None:
        session_epoch = session.get("identity_epoch", 0)
        session_epoch = session_epoch if type(session_epoch) is int else 0
        if session_epoch != expected_identity_epoch:
            return None
    result = session.get("start_result") if session else None
    return result if isinstance(result, dict) else None


async def _get_session(session_id: str) -> dict | None:
    redis_client = _get_redis()
    if redis_client is None:
        return _sessions.get(session_id)
    try:
        payload = await redis_client.get(_session_key(session_id))
    except Exception as exc:
        raise DiscoverySessionStoreUnavailable(
            "discovery session store is unavailable"
        ) from exc
    if not payload:
        _sessions.pop(session_id, None)
        return None
    try:
        session = json.loads(payload)
    except (TypeError, json.JSONDecodeError) as exc:
        raise DiscoverySessionStoreUnavailable(
            "discovery session data is invalid"
        ) from exc
    if not isinstance(session, dict):
        raise DiscoverySessionStoreUnavailable(
            "discovery session data is invalid"
        )
    _sessions[session_id] = session
    return session


async def get_session_person_id(session_id: str) -> str | None:
    session = await _get_session(session_id)
    if not session:
        return None
    person_id = str(session.get("person_id") or "").strip()
    return person_id or None


async def _set_session(
    session_id: str,
    data: dict,
    *,
    start_request_id: str | None = None,
) -> None:
    now = time.time()
    data.setdefault("created_at_epoch", now)
    data["updated_at_epoch"] = now
    redis_client = _get_redis()
    if redis_client is not None:
        person_id = str(data.get("person_id") or "").strip()
        if not person_id:
            raise DiscoverySessionStoreUnavailable(
                "discovery session has no owner"
            )
        try:
            # Not a transaction. These four keys - the session, the person's
            # session index, the start-request replay key and its index - hash
            # to four different slots, and the cache is cluster mode, where
            # MULTI/EXEC across slots is refused outright:
            #
            #   CROSSSLOT Keys in request don't hash to the same slot
            #
            # So every discovery start failed, every time, from the first one.
            # It surfaced as DiscoverySessionStoreUnavailable and a 503 saying
            # "please retry", which was never going to help.
            #
            # Atomicity across these four is not something the code needs. The
            # session blob is the record and lands in one SETEX of its own; the
            # rest are indexes that the next save rewrites and that expire on
            # their own. A partial write costs a lookup, not a session.
            async with redis_client.pipeline(transaction=False) as pipeline:
                pipeline.setex(
                    _session_key(session_id),
                    _SESSION_TTL_SECONDS,
                    json.dumps(data, ensure_ascii=True),
                )
                pipeline.sadd(_person_session_key(person_id), session_id)
                pipeline.expire(
                    _person_session_key(person_id),
                    _SESSION_TTL_SECONDS,
                )
                if start_request_id:
                    start_key = _start_request_key(person_id, start_request_id)
                    pipeline.setex(
                        start_key,
                        _SESSION_TTL_SECONDS,
                        session_id,
                    )
                    pipeline.sadd(_person_start_index_key(person_id), start_key)
                    pipeline.expire(
                        _person_start_index_key(person_id),
                        _SESSION_TTL_SECONDS,
                    )
                await pipeline.execute()
        except Exception as exc:
            raise DiscoverySessionStoreUnavailable(
                "discovery session could not be saved"
            ) from exc
    _sessions[session_id] = data
    if start_request_id:
        _start_requests[(str(data["person_id"]), start_request_id)] = session_id


def _get_session_lock(session_id: str) -> asyncio.Lock:
    lock = _session_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _session_locks[session_id] = lock
    return lock


def _discard_message_task(key: tuple[str, str], task: asyncio.Task) -> None:
    if _message_tasks.get(key) is task:
        _message_tasks.pop(key, None)


def _discard_completion_task(session_id: str, task: asyncio.Task) -> None:
    if _completion_tasks.get(session_id) is task:
        _completion_tasks.pop(session_id, None)


# ── Public API ────────────────────────────────────────────────────────────────


_ONBOARDING_CONTEXT_FIELDS = {
    "name",
    "title",
    "company",
    "career_stage",
    "motivators",
    "next_move",
    "work_setup",
    "risk_tolerance",
    "salary_target",
    "locations",
}

_DISCOVERY_KICKOFF_MESSAGE = "Hi, I'm ready to start my career discovery session."
# How long a completion may claim to be running before a poll stops believing
# it. Well past a slow extraction, well short of a spinner nobody escapes.
_COMPLETION_STALE_SECONDS = 300.0
_RESUMABLE_DISCOVERY_STATUSES = {"active", "ready_to_complete"}


def _public_session_state(
    session_id: str,
    session: dict[str, Any],
) -> dict[str, Any]:
    """Return only browser-safe state needed to resume the interview."""
    messages: list[dict[str, str]] = []
    raw_messages = session.get("messages")
    if isinstance(raw_messages, list):
        for index, raw_message in enumerate(raw_messages):
            if not isinstance(raw_message, dict):
                continue
            raw_role = raw_message.get("role")
            raw_content = raw_message.get("content")
            if not isinstance(raw_role, str) or not isinstance(raw_content, str):
                continue
            role = raw_role.strip()
            content = raw_content.strip()
            if role not in {"user", "assistant"} or not content:
                continue
            if index == 0 and role == "user" and content == _DISCOVERY_KICKOFF_MESSAGE:
                continue
            messages.append({"role": role, "content": content})

    turn_count = session.get("turn_count", 0)
    if (
        isinstance(turn_count, bool)
        or not isinstance(turn_count, (int, float))
        or not math.isfinite(float(turn_count))
    ):
        turn_count = 0
    turn_count = max(0, int(turn_count))
    extraction_ready = bool(session.get("extraction_ready", False))
    status = str(session.get("status") or "active")
    if status == "active" and extraction_ready:
        status = "ready_to_complete"
    latest_assistant = next(
        (
            item["content"]
            for item in reversed(messages)
            if item["role"] == "assistant"
        ),
        "",
    )
    raw_message_results = session.get("message_results")
    completed_request_ids: list[str] = []
    if isinstance(raw_message_results, dict):
        for request_id, entry in raw_message_results.items():
            if not isinstance(request_id, str) or not isinstance(entry, dict):
                continue
            if entry.get("accepted") is False:
                continue
            # Results cached before acceptance flags were introduced count as
            # completed for backward compatibility.
            completed_request_ids.append(request_id)
    return {
        "session_id": session_id,
        "person_id": str(session.get("person_id") or ""),
        "messages": messages,
        "message": latest_assistant,
        "turn": turn_count,
        "turn_count": turn_count,
        "phase": _discovery_phase(turn_count),
        "min_turns": MIN_TURNS,
        "max_turns": _planned_questions(session),
        "planned_questions": _planned_questions(session),
        "status": status,
        "extraction_ready": extraction_ready,
        "can_complete": turn_count >= MIN_TURNS,
        "completed_request_ids": completed_request_ids,
    }


def _session_recency(
    session_id: str,
    session: dict[str, Any],
) -> tuple[float, float, int, str]:
    def finite_timestamp(value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0.0
        return float(value) if math.isfinite(float(value)) else 0.0

    turn_count = session.get("turn_count", 0)
    if (
        isinstance(turn_count, bool)
        or not isinstance(turn_count, (int, float))
        or not math.isfinite(float(turn_count))
    ):
        turn_count = 0
    return (
        finite_timestamp(session.get("created_at_epoch")),
        finite_timestamp(session.get("updated_at_epoch")),
        max(0, int(turn_count)),
        session_id,
    )


def _session_identity_epoch(session: dict[str, Any]) -> int:
    """Epoch zero covers sessions created before the watermark was deployed."""
    value = session.get("identity_epoch", 0)
    return value if type(value) is int and value >= 0 else 0


async def _repair_pending_session_acceptance(
    session_id: str,
    person_id: str,
) -> dict[str, Any] | None:
    """Finish durable acceptance for replies cached before a transient failure."""
    async with _get_session_lock(session_id):
        session = await _get_session(session_id)
        if not session or str(session.get("person_id") or "") != person_id:
            return session
        message_results = session.get("message_results")
        if not isinstance(message_results, dict) or not any(
            isinstance(entry, dict) and entry.get("accepted") is False
            for entry in message_results.values()
        ):
            return session

        async with semantic_memory.person_ingestion_guard(
            person_id,
            expected_identity_epoch=_session_identity_epoch(session),
        ):
            session = await _get_session(session_id)
            if not session or str(session.get("person_id") or "") != person_id:
                return session
            repaired_session = copy.deepcopy(session)
            repaired_results = repaired_session.get("message_results")
            if not isinstance(repaired_results, dict):
                return session
            for request_id, entry in repaired_results.items():
                if not isinstance(entry, dict) or entry.get("accepted") is not False:
                    continue
                result = entry.get("result")
                turn = result.get("turn") if isinstance(result, dict) else None
                message = entry.get("message")
                question = entry.get("question")
                source_interaction_id = entry.get("source_interaction_id")
                if (
                    isinstance(turn, bool)
                    or not isinstance(turn, (int, float))
                    or not math.isfinite(float(turn))
                    or not isinstance(message, str)
                    or not message
                    or not isinstance(question, str)
                    or not isinstance(source_interaction_id, str)
                    or not source_interaction_id
                ):
                    raise DiscoverySessionStoreUnavailable(
                        "pending discovery acceptance state is incomplete"
                    )
                turn_index = max(0, int(turn) - 1)
                await _record_discovery_answer_accepted(
                    person_id,
                    session_id,
                    turn_index,
                    message,
                    question=question,
                    source_interaction_id=source_interaction_id,
                )
                entry["accepted"] = True
                repaired_session.setdefault("accepted_interactions", {})[
                    str(turn_index)
                ] = source_interaction_id
            await _set_session(session_id, repaired_session)
            return repaired_session


async def get_current_discovery_session(
    person_id: str,
    *,
    session_id_hint: str | None = None,
    request_id_hint: str | None = None,
) -> dict[str, Any] | None:
    """Recover the owner's current resumable session from shared state.

    The browser's ID is only a discovery hint. Ownership, status, and recency
    are determined from server-side state. The latest-started interview wins,
    even if an older tab was touched later. If that newest interview completed,
    an older abandoned session is deliberately not resurrected. A request-ID
    hint may recover the exact session that already processed a retrying turn,
    including a session that completed before its HTTP response reached a voice
    worker.
    """
    candidate_ids: set[str] = set()
    normalized_hint = str(session_id_hint or "").strip()
    if normalized_hint:
        candidate_ids.add(normalized_hint)

    redis_client = _get_redis()
    if redis_client is None:
        candidate_ids.update(
            session_id
            for session_id, session in _sessions.items()
            if str(session.get("person_id") or "") == person_id
        )
    else:
        try:
            indexed_ids = await redis_client.smembers(_person_session_key(person_id))
        except Exception as exc:
            raise DiscoverySessionStoreUnavailable(
                "discovery session index is unavailable"
            ) from exc
        for raw_session_id in indexed_ids:
            if isinstance(raw_session_id, bytes):
                raw_session_id = raw_session_id.decode("utf-8", errors="strict")
            normalized_session_id = str(raw_session_id).strip()
            if normalized_session_id:
                candidate_ids.add(normalized_session_id)

    owned_sessions: list[tuple[str, dict[str, Any]]] = []
    for session_id in candidate_ids:
        session = await _get_session(session_id)
        if not session:
            continue
        if str(session.get("person_id") or "") != person_id:
            continue
        owned_sessions.append((session_id, session))

    if not owned_sessions:
        return None
    normalized_request_id = str(request_id_hint or "").strip()
    if normalized_request_id:
        replay_sessions = []
        for session_id, session in owned_sessions:
            message_results = session.get("message_results")
            if (
                isinstance(message_results, dict)
                and normalized_request_id in message_results
            ):
                replay_sessions.append((session_id, session))
        if replay_sessions:
            session_id, session = max(
                replay_sessions,
                key=lambda item: _session_recency(item[0], item[1]),
            )
            session = await _repair_pending_session_acceptance(
                session_id,
                person_id,
            )
            return (
                _public_session_state(session_id, session)
                if session is not None
                else None
            )
    session_id, session = max(
        owned_sessions,
        key=lambda item: _session_recency(item[0], item[1]),
    )
    if str(session.get("status") or "active") not in _RESUMABLE_DISCOVERY_STATUSES:
        return None
    session = await _repair_pending_session_acceptance(session_id, person_id)
    if not session:
        return None
    if str(session.get("status") or "active") not in _RESUMABLE_DISCOVERY_STATUSES:
        return None
    return _public_session_state(session_id, session)


def _allowlisted_onboarding_context(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Drop cached profile/resume fields that are not onboarding answers."""
    if not isinstance(raw, dict):
        return {}
    return {
        key: copy.deepcopy(value)
        for key, value in raw.items()
        if key in _ONBOARDING_CONTEXT_FIELDS
    }


async def start_discovery(
    person_id: str,
    career_dna_summary: str = "",
    onboarding_answers: dict[str, Any] | None = None,
    request_id: str | None = None,
    resume_sections: list[str] | None = None,
) -> dict[str, Any]:
    """Start a new discovery session. Returns session_id + first question."""
    operation_identity_epoch = await semantic_memory.person_identity_epoch(person_id)
    operation_identity_epoch = (
        operation_identity_epoch
        if type(operation_identity_epoch) is int
        else 0
    )
    cached = await _get_start_result(
        person_id,
        request_id,
        expected_identity_epoch=operation_identity_epoch,
    )
    if cached is not None:
        return cached
    session_id = str(uuid.uuid4())
    onboarding_answers = _allowlisted_onboarding_context(onboarding_answers)
    canonical_summary = await _load_canonical_summary(person_id)
    plan = await _load_interview_plan(person_id, resume_sections)
    # The onboarding form sends the account's name. The interview is about the
    # person the resume names, and greeted "Sneha" while reading Prajesh's CV.
    if plan.get("identity_name"):
        onboarding_answers = {**onboarding_answers, "name": plan["identity_name"]}

    context_parts = []
    if canonical_summary:
        context_parts.append(
            "I already have their resume on file. Here is its canonical graph "
            f"summary:\n{canonical_summary}"
        )
    if onboarding_answers:
        context_parts.append(
            "The user also provided these structured onboarding answers. Treat "
            "them as user-supplied facts, preserve their exact values, and clarify "
            "rather than overwrite anything ambiguous:\n"
            f"{json.dumps(onboarding_answers, ensure_ascii=True, sort_keys=True)}"
        )

    context = ""
    if context_parts:
        context = (
            "\n\nKnown source context:\n"
            + "\n\n".join(context_parts)
            + "\nBuild on this context and do not ask for facts already clear."
        )
    system = DISCOVERY_SYSTEM + context + _plan_context(plan)

    async with semantic_memory.person_ingestion_guard(
        person_id,
        expected_identity_epoch=operation_identity_epoch,
    ) as identity_epoch:
        identity_epoch = identity_epoch if type(identity_epoch) is int else 0
        cached = await _get_start_result(
            person_id,
            request_id,
            expected_identity_epoch=operation_identity_epoch,
        )
        if cached is not None:
            return cached
        if onboarding_answers:
            await _persist_onboarding_evidence(person_id, onboarding_answers)
        response = await gateway.generate(
            task="discovery",
            max_tokens=512,
            system=_system_for_turn(system, 1, plan),
            user=_DISCOVERY_KICKOFF_MESSAGE,
        )
        first_message = response.text.replace(
            _EXTRACTION_READY_MARKER,
            "",
        ).strip()
        first_message = _validated_stage_message(
            first_message,
            turn=1,
            canonical_summary=canonical_summary,
            onboarding_answers=onboarding_answers,
        )
        call_usage = _response_usage(response, stage="discovery")

        result = {
            "session_id": session_id,
            "person_id": person_id,
            "message": first_message,
            "turn": 1,
            "phase": _discovery_phase(1),
            "min_turns": MIN_TURNS,
            "max_turns": plan["planned_questions"],
            "planned_questions": plan["planned_questions"],
            "extraction_ready": False,
            "can_complete": False,
            "status": "active",
            "tokens_used": call_usage["total_tokens"],
            "estimated_cost_usd": call_usage["estimated_cost_usd"],
            "ai_usage": {
                "current": call_usage,
                "cumulative": _summarize_usage([call_usage]),
            },
        }
        await _set_session(session_id, {
            "person_id": person_id,
            "identity_epoch": identity_epoch,
            "system": system,
            "plan": plan,
            "career_dna_summary": canonical_summary,
            "onboarding_answers": onboarding_answers,
            "messages": [
                {"role": "user", "content": _DISCOVERY_KICKOFF_MESSAGE},
                {"role": "assistant", "content": first_message},
            ],
            "turn_count": 1,
            "extraction_ready": False,
            "status": "active",
            "ai_usage": [call_usage],
            "start_result": result,
        }, start_request_id=request_id)
        return result


async def send_message(
    session_id: str,
    user_message: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Coalesce concurrent retries and replay completed request IDs safely."""
    request_token = request_id or hashlib.sha256(user_message.encode()).hexdigest()
    request_key = (session_id, request_token)
    task = _message_tasks.get(request_key)
    if task is None:
        task = asyncio.create_task(
            _send_message_once(session_id, user_message, request_id=request_id)
        )
        _message_tasks[request_key] = task
        task.add_done_callback(
            lambda completed, key=request_key: _discard_message_task(key, completed)
        )
    try:
        return await asyncio.shield(task)
    finally:
        if task.done():
            _discard_message_task(request_key, task)


def _cached_message_result(
    session: dict[str, Any],
    request_id: str | None,
    user_message: str,
) -> dict[str, Any] | None:
    if not request_id:
        return None
    entry = session.get("message_results", {}).get(request_id)
    if not entry:
        return None
    message_hash = hashlib.sha256(user_message.encode()).hexdigest()
    if entry.get("message_hash") != message_hash:
        raise ValueError("request_id was already used for a different answer")
    result = entry.get("result")
    return result if isinstance(result, dict) else None


def _latest_assistant_question(session: dict[str, Any]) -> str:
    for message in reversed(session.get("messages") or []):
        if message.get("role") == "assistant":
            return str(message.get("content") or "")
    return ""


def _cached_message_question(
    session: dict[str, Any],
    request_id: str | None,
) -> str:
    if request_id:
        entry = session.get("message_results", {}).get(request_id)
        if isinstance(entry, dict) and isinstance(entry.get("question"), str):
            return entry["question"]
    return ""


async def _send_message_once(
    session_id: str,
    user_message: str,
    *,
    request_id: str | None = None,
) -> dict[str, Any]:
    async with _get_session_lock(session_id):
        session = await _get_session(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found or expired")

        async with semantic_memory.person_ingestion_guard(
            session["person_id"],
            expected_identity_epoch=_session_identity_epoch(session),
        ):
            # Another worker may have advanced the session while this worker
            # waited on the durable person lock. Always reload shared state.
            session = await _get_session(session_id)
            if not session:
                raise ValueError(f"Session {session_id} not found or expired")
            cached = _cached_message_result(session, request_id, user_message)
            if cached is not None:
                question = _cached_message_question(session, request_id)
                turn_index = max(0, int(cached.get("turn") or 1) - 1)
                interaction_event_id = await _persist_discovery_answer(
                    session["person_id"],
                    session_id,
                    turn_index,
                    user_message,
                    request_id=request_id,
                    question=question,
                )
                await _record_discovery_answer_accepted(
                    session["person_id"],
                    session_id,
                    turn_index,
                    user_message,
                    question=question,
                    source_interaction_id=interaction_event_id,
                )
                repaired_session = copy.deepcopy(session)
                entry = repaired_session.get("message_results", {}).get(request_id)
                if isinstance(entry, dict):
                    entry["accepted"] = True
                    entry["source_interaction_id"] = interaction_event_id
                repaired_session.setdefault("accepted_interactions", {})[
                    str(turn_index)
                ] = interaction_event_id
                try:
                    await _set_session(session_id, repaired_session)
                except Exception as exc:
                    raise DiscoveryAnswerStoredError(
                        "answer accepted; discovery acceptance status failed"
                    ) from exc
                return cached
            if session["status"] != "active":
                raise ValueError(f"Session {session_id} is {session['status']}")
            result = await _send_message_guarded(
                session_id,
                user_message,
                session,
                request_id=request_id,
            )
            return result


async def _send_message_guarded(
    session_id: str,
    user_message: str,
    session: dict[str, Any],
    *,
    request_id: str | None = None,
) -> dict[str, Any]:
    # Work on a copy so a provider/graph/Redis failure cannot advance the
    # process-local fallback before the durable state is committed.
    session = copy.deepcopy(session)
    person_id = session["person_id"]
    turn_index = session["turn_count"]
    question = _latest_assistant_question(session)
    # The raw answer is the user's durable record. Persist it before any
    # provider work and keep it even if response generation or the ephemeral
    # discovery-session commit fails. A retry uses the same request identity and
    # therefore replays this write without creating another evidence node.
    interaction_event_id = await _persist_discovery_answer(
        person_id,
        session_id,
        turn_index,
        user_message,
        request_id=request_id,
        question=question,
    )
    try:
        pending_messages = [
            *session["messages"],
            {"role": "user", "content": user_message},
        ]

        next_turn = session["turn_count"] + 1
        response = await gateway.generate(
            task="discovery",
            max_tokens=512,
            system=_system_for_turn(
                session["system"],
                next_turn,
                session.get("plan"),
            ),
            messages=pending_messages,
        )

        assistant_message = response.text.strip()
        call_usage = _response_usage(response, stage="discovery")
        session.setdefault("ai_usage", []).append(call_usage)
        provider_ready = _EXTRACTION_READY_MARKER in assistant_message
        display_message = assistant_message.replace(
            _EXTRACTION_READY_MARKER,
            "",
        ).strip()
        can_complete = next_turn >= MIN_TURNS

        # A provider marker is advisory. The server owns the minimum-conversation
        # invariant so one overeager response cannot skip the deeper follow-ups.

        extraction_ready = (
            (provider_ready and can_complete)
            or next_turn >= _planned_questions(session)
        )
        if not extraction_ready:
            display_message = _validated_stage_message(
                display_message,
                turn=next_turn,
                canonical_summary=session.get("career_dna_summary", ""),
                onboarding_answers=session.get("onboarding_answers", {}),
                user_message=user_message,
                target=_plan_target_for_turn(session.get("plan"), next_turn),
            )
        elif not display_message:
            display_message = _EXTRACTION_READY_CLOSING_MESSAGE
        assistant_message = display_message
        session["turn_count"] = next_turn
        session["extraction_ready"] = extraction_ready
        if extraction_ready:
            session["status"] = "ready_to_complete"

        session["messages"] = [
            *pending_messages,
            {"role": "assistant", "content": assistant_message},
        ]
        result = {
            "session_id": session_id,
            "message": display_message,
            "turn": session["turn_count"],
            "phase": _discovery_phase(session["turn_count"]),
            "min_turns": MIN_TURNS,
            "max_turns": _planned_questions(session),
            "planned_questions": _planned_questions(session),
            "extraction_ready": extraction_ready,
            "can_complete": can_complete,
            "status": "ready_to_complete" if extraction_ready else "active",
            "tokens_used": call_usage["total_tokens"],
            "estimated_cost_usd": call_usage["estimated_cost_usd"],
            "ai_usage": {
                "current": call_usage,
                "cumulative": _summarize_usage(session["ai_usage"]),
            },
        }
        if request_id:
            cache = session.setdefault("message_results", {})
            cache[request_id] = {
                "message_hash": hashlib.sha256(user_message.encode()).hexdigest(),
                "message": user_message,
                "question": question,
                "result": result,
                "accepted": False,
                "source_interaction_id": interaction_event_id,
            }
            while len(cache) > 64:
                cache.pop(next(iter(cache)))
        # Advanced state and replay result are one Redis transaction, so a lost
        # HTTP response can be retried without advancing the interview twice.
        await _set_session(session_id, session)
        await _record_discovery_answer_accepted(
            person_id,
            session_id,
            turn_index,
            user_message,
            question=question,
            source_interaction_id=interaction_event_id,
        )
        if request_id:
            entry = session.get("message_results", {}).get(request_id)
            if isinstance(entry, dict):
                entry["accepted"] = True
                entry["source_interaction_id"] = interaction_event_id
        session.setdefault("accepted_interactions", {})[
            str(turn_index)
        ] = interaction_event_id
        try:
            await _set_session(session_id, session)
        except Exception as exc:
            raise DiscoveryAnswerStoredError(
                "answer accepted; discovery acceptance status failed"
            ) from exc
        return result
    except DiscoveryAnswerStoredError:
        raise
    except Exception as exc:
        if request_id:
            try:
                committed_session = await _get_session(session_id)
                committed = (
                    _cached_message_result(
                        committed_session or {},
                        request_id,
                        user_message,
                    )
                    if committed_session
                    else None
                )
            except Exception:
                committed = None
            if committed is not None:
                await _record_discovery_answer_accepted(
                    person_id,
                    session_id,
                    turn_index,
                    user_message,
                    question=question,
                    source_interaction_id=interaction_event_id,
                )
                repaired_session = copy.deepcopy(committed_session)
                entry = repaired_session.get("message_results", {}).get(request_id)
                if isinstance(entry, dict):
                    entry["accepted"] = True
                    entry["source_interaction_id"] = interaction_event_id
                repaired_session.setdefault("accepted_interactions", {})[
                    str(turn_index)
                ] = interaction_event_id
                try:
                    await _set_session(session_id, repaired_session)
                except Exception as status_exc:
                    raise DiscoveryAnswerStoredError(
                        "answer accepted; discovery acceptance status failed"
                    ) from status_exc
                return committed
        raise DiscoveryAnswerStoredError(
            "answer stored; discovery response generation failed"
        ) from exc


def start_completion(session_id: str) -> asyncio.Task:
    """Return the single in-flight completion task, starting it if needed.

    The task deliberately outlives the request that started it. Building a
    Career DNA can outrun the caller's deadline, and the caller going away is
    no reason to throw away an extraction that has already been paid for.
    """
    task = _completion_tasks.get(session_id)
    if task is None or task.done():
        task = asyncio.create_task(_run_completion(session_id))
        _completion_tasks[session_id] = task
        task.add_done_callback(
            lambda completed, sid=session_id: _discard_completion_task(sid, completed)
        )
    return task


async def complete_discovery(session_id: str) -> dict[str, Any]:
    """Coalesce concurrent completion retries for a discovery session."""
    task = start_completion(session_id)
    try:
        return await asyncio.shield(task)
    finally:
        if task.done():
            _discard_completion_task(session_id, task)


async def _run_completion(session_id: str) -> dict[str, Any]:
    """Run one completion and leave a durable record of how it ended.

    Without this record a completion that finishes after its caller has gone is
    invisible to the next page load, and a failure is lost entirely.
    """
    await _mark_completion_started(session_id)
    try:
        result = await _complete_discovery_once(session_id)
    except ValueError:
        # Not a completion failure: the session is missing, or too short to be
        # completed at all. There is nothing about it worth remembering.
        await _clear_completion_started(session_id)
        raise
    except asyncio.CancelledError:
        await _clear_completion_started(session_id)
        raise
    except Exception as exc:
        await _record_completion_failure(
            session_id,
            _completion_failure_reason(exc),
        )
        raise
    if result.get("status") != "completed":
        await _record_completion_failure(
            session_id,
            str(result.get("reason") or "completion_incomplete"),
        )
    return result


def _completion_failure_reason(exc: BaseException) -> str:
    """Map a failure to a short, machine-readable reason.

    Never the exception's own text: it can carry raw provider output, and this
    reason is served to the browser.
    """
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "extraction_provider_timeout"
    if isinstance(exc, ProviderResponseError):
        return "extraction_provider_failed"
    if isinstance(exc, DiscoverySessionStoreUnavailable):
        return "session_store_unavailable"
    if isinstance(exc, semantic_memory.PersonErasedError):
        return "identity_erased"
    return "completion_failed"


async def _update_completion_marker(
    session_id: str,
    mutate: Callable[[dict[str, Any]], bool],
) -> None:
    """Best-effort write of completion bookkeeping onto the session."""
    try:
        async with _get_session_lock(session_id):
            session = await _get_session(session_id)
            if not session or not mutate(session):
                return
            await _set_session(session_id, session)
    except Exception as exc:
        # Bookkeeping must never be the thing that fails a completion.
        logger.warning(
            "discovery_completion_marker_write_failed session_id=%s error_type=%s",
            session_id,
            type(exc).__name__,
        )


def _clear_completion_progress(session: dict[str, Any]) -> None:
    """Forget that a completion attempt is in flight."""
    session.pop("completion_in_progress", None)
    session.pop("completion_started_at", None)


def _mark_started(session: dict[str, Any]) -> bool:
    if session.get("completion_result") is not None:
        return False
    session["completion_in_progress"] = True
    session["completion_started_at"] = time.time()
    session.pop("completion_error_reason", None)
    return True


def _clear_started(session: dict[str, Any]) -> bool:
    if not session.get("completion_in_progress"):
        return False
    _clear_completion_progress(session)
    return True


async def _mark_completion_started(session_id: str) -> None:
    await _update_completion_marker(session_id, _mark_started)


async def _clear_completion_started(session_id: str) -> None:
    await _update_completion_marker(session_id, _clear_started)


async def _record_completion_failure(session_id: str, reason: str) -> None:
    def mutate(session: dict[str, Any]) -> bool:
        if session.get("completion_result") is not None:
            # A later attempt already succeeded; do not shadow it.
            return False
        _clear_completion_progress(session)
        session["completion_error_reason"] = reason
        return True

    await _update_completion_marker(session_id, mutate)


async def _record_extraction_failure(
    session_id: str,
    session: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, Any]:
    """Persist one structured extraction failure onto the live session.

    Every extraction failure leaves the same four marks, and repeating them at
    each exit was what let the set drift apart. The session in hand also
    carries usage recorded during the attempt, so it is written whole here
    rather than re-read.
    """
    session["last_completion_error"] = result
    session["completion_error_reason"] = result["reason"]
    _clear_completion_progress(session)
    await _set_session(session_id, session)
    return result


def _completion_marker_is_live(started_at: Any) -> bool:
    """Is an in-progress marker recent enough to still be believed?

    The marker is believed only while its start time sits within one stale
    window of now, in either direction. A one-sided check reads anything in
    the future — a clock-skewed peer, a far-future stamp, an infinity — as
    eternally live, which is the permanent spinner this guard exists to
    prevent. A stamp too far out to be a time at all cannot age out either, so
    it reads as stale rather than raising.
    """
    if isinstance(started_at, bool) or not isinstance(started_at, (int, float)):
        return False
    try:
        elapsed = time.time() - float(started_at)
    except (OverflowError, ValueError):
        return False
    return abs(elapsed) < _COMPLETION_STALE_SECONDS


def _completion_state(
    session_id: str,
    session: dict[str, Any],
) -> tuple[str, str | None]:
    """How the last completion attempt for this session ended."""
    if (
        session.get("completion_result") is not None
        or session.get("status") == "completed"
    ):
        return "completed", None
    task = _completion_tasks.get(session_id)
    if task is not None and not task.done():
        return "in_progress", None
    if session.get("completion_in_progress"):
        # The task runs in one process; a poll can land on another. Trust the
        # durable marker, but not forever — the process carrying the work can
        # die, and a spinner that never resolves is the bug we came here to fix.
        started_at = session.get("completion_started_at")
        if _completion_marker_is_live(started_at):
            return "in_progress", None
        # No usable start time means the marker cannot be aged out, and a
        # marker that can never expire is the permanent spinner this guard
        # exists to prevent. Read it as stale, not as eternally live.
        return "failed", "completion_interrupted"
    reason = session.get("completion_error_reason")
    if not reason:
        last_error = session.get("last_completion_error")
        if isinstance(last_error, dict):
            reason = last_error.get("reason")
    if reason:
        return "failed", str(reason)
    return "not_started", None


async def _complete_discovery_once(session_id: str) -> dict[str, Any]:
    async with _get_session_lock(session_id):
        session = await _get_session(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found")
        if session.get("completion_result") is not None:
            return session["completion_result"]
        if session["turn_count"] < MIN_TURNS:
            raise ValueError(
                f"Too few turns ({session['turn_count']}). Minimum is {MIN_TURNS}."
            )

        person_id = session["person_id"]
        async with semantic_memory.person_ingestion_guard(
            person_id,
            expected_identity_epoch=_session_identity_epoch(session),
        ):
            session = await _get_session(session_id)
            if not session:
                raise ValueError(f"Session {session_id} not found")
            if session.get("completion_result") is not None:
                return session["completion_result"]
            return await _complete_discovery_guarded(
                session_id,
                session,
                person_id,
            )


def _event_content(event: dict[str, Any]) -> dict[str, Any]:
    content = event.get("content")
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        try:
            decoded = json.loads(content)
        except json.JSONDecodeError:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


async def _load_accepted_discovery_interactions(
    person_id: str,
    session_id: str,
) -> dict[str, dict[str, Any]]:
    """Load accepted, non-retracted user answers from the durable ledger."""
    events = await episodic_memory.get_session_events(
        person_id,
        session_id,
        limit=100,
    )
    raw_answers: dict[str, dict[str, Any]] = {}
    accepted: dict[str, dict[str, Any]] = {}
    retracted: set[str] = set()

    for event in events:
        content = _event_content(event)
        turn_type = event.get("turn_type")
        if turn_type == "discovery_answer":
            event_id = str(event.get("id") or "").strip()
            message = content.get("message")
            if (
                event_id
                and event.get("source") == "user"
                and isinstance(message, str)
                and message.strip()
                and content.get("profile_eligible") is False
                and content.get("resume_eligible") is False
            ):
                raw_answers[event_id] = content
            continue

        source_id = str(content.get("source_interaction_id") or "").strip()
        if not source_id:
            continue
        if turn_type == "discovery_answer_retracted":
            retracted.add(source_id)
            accepted.pop(source_id, None)
            continue
        if (
            turn_type == "discovery_answer_accepted"
            and event.get("source") == "user"
            and content.get("coaching_eligible") is True
            and content.get("profile_eligible") is False
            and content.get("resume_eligible") is False
        ):
            accepted[source_id] = content

    grounded: dict[str, dict[str, Any]] = {}
    for source_id, marker in accepted.items():
        if source_id in retracted:
            continue
        raw = raw_answers.get(source_id)
        if raw is None:
            continue
        raw_message = raw.get("message")
        if marker.get("message") != raw_message:
            continue
        if marker.get("turn_index") != raw.get("turn_index"):
            continue
        if marker.get("question") != raw.get("question"):
            continue
        grounded[source_id] = {
            "message": raw_message,
            "question": raw.get("question") or "",
            "turn_index": raw.get("turn_index"),
        }
    return grounded


def _accepted_extraction_transcript(
    accepted_interactions: dict[str, dict[str, Any]],
) -> str:
    """Render only durable accepted answers with their stable source IDs."""
    records = [
        {
            "accepted_interaction_id": source_id,
            "turn_index": record.get("turn_index"),
            "assistant_question": record.get("question") or "",
            "user_answer": record.get("message") or "",
        }
        for source_id, record in accepted_interactions.items()
    ]
    records.sort(key=lambda record: (
        record["turn_index"]
        if isinstance(record["turn_index"], int)
        else MAX_PLANNED_TURNS + 1,
        record["accepted_interaction_id"],
    ))
    return json.dumps(records, ensure_ascii=True, indent=2)


_STORY_QUESTION_PHRASES = (
    "tell me about a time",
    "describe a time",
    "share an example",
    "tell me about an experience",
    "describe an experience",
    "share an experience",
    "walk me through a time",
    "walk me through an experience",
    "thinking back to a time",
    "what happened when",
    "which experience",
    "what experience",
    "a moment when",
    "a time when",
    "your defining story",
)


def _deterministic_grounded_story_fallback(
    accepted_interactions: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Build one exact, grounded story only from a clearly story-led answer.

    This is deliberately not an extractor. It neither summarizes nor interprets
    an answer: a qualifying durable answer is copied, apart from harmless outer
    whitespace, into both the fact and its evidence quote. A short
    acknowledgement is not enough to become a defining story, even when it
    follows a story-oriented question.
    """
    candidates: list[tuple[int, str, str]] = []
    for source_id, interaction in accepted_interactions.items():
        if (
            not isinstance(source_id, str)
            or not source_id.strip()
            or source_id != source_id.strip()
            or len(source_id) > 200
            or not isinstance(interaction, dict)
        ):
            continue
        question = interaction.get("question")
        raw_answer = interaction.get("message")
        if not isinstance(question, str) or not isinstance(raw_answer, str):
            continue
        answer = raw_answer.strip()
        if len(answer) < 40 or len(answer.split()) < 8:
            continue

        normalized_question = unicodedata.normalize("NFKC", question).casefold()
        explicitly_story_oriented = any(
            phrase in normalized_question for phrase in _STORY_QUESTION_PHRASES
        )
        shaped_experience_question = (
            ("experience" in normalized_question or "moment" in normalized_question)
            and any(
                word in normalized_question
                for word in ("shaped", "changed", "taught", "learned")
            )
        )
        if not explicitly_story_oriented and not shaped_experience_question:
            continue

        turn_index = interaction.get("turn_index")
        candidates.append((
            turn_index if isinstance(turn_index, int) else -1,
            source_id,
            answer,
        ))

    if not candidates:
        return None

    _turn_index, source_id, answer = max(candidates, key=lambda item: (item[0], item[1]))
    return {
        "defining_story": answer,
        "evidence": {
            "defining_story": {
                "source_interaction_id": source_id,
                "quote": answer,
            }
        },
    }


async def _complete_discovery_guarded(
    session_id: str,
    session: dict[str, Any],
    person_id: str,
) -> dict[str, Any]:
    accepted_interactions = await _load_accepted_discovery_interactions(
        person_id,
        session_id,
    )
    if session.get("completion_extraction") is None:
        transcript = _accepted_extraction_transcript(accepted_interactions)
        source_context = []
        if session.get("career_dna_summary"):
            source_context.append(
                "Canonical Career DNA summary:\n"
                f"{session['career_dna_summary']}"
            )
        if session.get("onboarding_answers"):
            source_context.append(
                "Exact user-provided onboarding answers:\n"
                + json.dumps(
                    session["onboarding_answers"],
                    ensure_ascii=True,
                    sort_keys=True,
                )
            )
        source_context_text = "\n\n".join(source_context) or "None provided."
        extraction_prompt = (
            "Background context (not eligible as extraction evidence):\n\n"
            f"{source_context_text}\n\n"
            "ACCEPTED discovery transcript (the only eligible evidence):\n\n"
            f"{transcript}"
        )
        truncated_first_attempt = False
        for attempt in range(2):
            attempt_prompt = extraction_prompt
            if attempt == 1 and truncated_first_attempt:
                # Nothing was wrong with the facts; the reply simply did not fit.
                attempt_prompt += (
                    "\n\nRE-EXTRACTION REQUIREMENT: The previous reply was cut "
                    "off before it was valid JSON. Return the same extraction "
                    "again as ONE complete JSON object, and keep every evidence "
                    "quote to the shortest substring that still supports its "
                    "fact. Do not add commentary before or after the JSON."
                )
            elif attempt == 1:
                # This retry used to demand exactly ONE fact, which turned a
                # citation problem into a near-empty Career DNA every time it
                # ran. The extraction was never the thing at fault; its evidence
                # was. Ask for the same breadth again, cited properly.
                attempt_prompt += (
                    "\n\nRE-EXTRACTION REQUIREMENT: The previous attempt was "
                    "rejected because its evidence did not support its facts. "
                    "Extract the SAME full set of career facts again - do not "
                    "reduce or narrow the extraction - and this time make every "
                    "evidence quote an exact, case-sensitive substring copied "
                    "from one USER_ANSWER, with source_interaction_id set to "
                    "that answer's exact accepted interaction ID. For a copied "
                    "fact (target role, industry, company, location, motivator) "
                    "the quote must contain that fact's own wording. For an enum "
                    "fact the quote must contain the user's phrasing that the "
                    "enum stands for. For hidden_strengths and defining_story "
                    "the quote must be the passage of the user's answer your "
                    "summary is drawn from. Omit only the facts you genuinely "
                    "cannot cite."
                )
            try:
                extraction_response = await gateway.generate(
                    task="extraction",
                    # Transcription of accepted answers into a schema, like
                    # the resume read: a thinking model spends this budget
                    # thinking and cuts the JSON off (the 70889ee incident).
                    reasoning=False,
                    max_tokens=_extraction_token_budget(
                        accepted_interactions,
                        attempt=attempt,
                    ),
                    system=EXTRACTION_SYSTEM,
                    user=attempt_prompt,
                )
            except Exception as exc:
                # This call used to sit outside every try in this function, so a
                # provider timeout escaped the structured-result path entirely
                # and the completion looked like a generic server failure with
                # no recorded reason. Keep it retryable and say why it failed.
                result = _extraction_error_result(
                    session_id=session_id,
                    raw="",
                    usage_result=_usage_after_failed_extraction_call(session),
                    reason=_completion_failure_reason(exc),
                )
                await _record_extraction_failure(session_id, session, result)
                logger.warning(
                    "discovery_extraction_call_failed session_id=%s "
                    "attempt=%s error_type=%s reason=%s",
                    session_id,
                    attempt,
                    type(exc).__name__,
                    result["reason"],
                )
                return result

            raw = extraction_response.text.strip()
            extraction_usage = _response_usage(
                extraction_response,
                stage="extraction",
            )
            session.setdefault("ai_usage", []).append(extraction_usage)
            usage_result = _completed_usage(session["ai_usage"], extraction_usage)

            try:
                extracted = extract_json(raw)
                if not isinstance(extracted, dict):
                    raise ProviderResponseError(
                        "Discovery extraction must be a JSON object"
                    )
            except ProviderResponseError:
                if attempt == 0:
                    # Retry before giving up. The common cause is a reply that
                    # ran past its token budget, which the next attempt gets
                    # more room for; a genuinely malformed provider response
                    # fails the same way on the second pass.
                    truncated_first_attempt = True
                    continue
                result = _extraction_error_result(
                    session_id=session_id,
                    raw=raw,
                    usage_result=usage_result,
                    reason="extraction_parse_failed",
                )
                # Do not make one malformed provider response terminal. Concurrent
                # callers still share the in-flight task, while an explicit later
                # retry gets a fresh extraction attempt.
                return await _record_extraction_failure(
                    session_id,
                    session,
                    result,
                )

            try:
                extracted, has_supported_facts = (
                    _admit_supported_discovery_facts_for_completion(
                        extracted,
                        accepted_interactions,
                    )
                )
                if not has_supported_facts and attempt == 0:
                    continue
                if not has_supported_facts:
                    grounded_fallback = _deterministic_grounded_story_fallback(
                        accepted_interactions,
                    )
                    if grounded_fallback is not None:
                        extracted = grounded_fallback
                extracted = _validate_grounded_discovery_extraction(
                    extracted,
                    accepted_interactions,
                )
            except ProviderResponseError as exc:
                result = _extraction_error_result(
                    session_id=session_id,
                    raw=raw,
                    usage_result=usage_result,
                    reason="extraction_validation_failed",
                    detail=str(exc),
                )
                return await _record_extraction_failure(
                    session_id,
                    session,
                    result,
                )
            break

        session["completion_extraction"] = extracted
        session["completion_extraction_usage"] = extraction_usage
        await _set_session(session_id, session)
    else:
        extracted = session["completion_extraction"]
        extraction_usage = session["completion_extraction_usage"]
        usage_result = _completed_usage(
            session.get("ai_usage", []), extraction_usage
        )

    await _write_discovery_to_graph(
        person_id,
        extracted,
        session_id,
        accepted_interactions=accepted_interactions,
    )

    session["status"] = "completed"
    session["extracted"] = extracted
    session.pop("last_completion_error", None)
    session.pop("completion_error_reason", None)
    _clear_completion_progress(session)
    result = {
        "status": "completed",
        "session_id": session_id,
        "person_id": person_id,
        "turns_completed": session["turn_count"],
        "extracted": extracted,
        "confidence": extracted.get("confidence", 0.0),
        "tokens_used": usage_result["total"]["total_tokens"],
        "estimated_cost_usd": usage_result["total"]["estimated_cost_usd"],
        "ai_usage": usage_result,
    }
    session["completion_result"] = result
    await _set_session(session_id, session)
    return result


async def get_session_status(session_id: str) -> dict[str, Any]:
    """Return current session state without advancing it.

    This answers for a completed session too. A completed session has left
    ``_RESUMABLE_DISCOVERY_STATUSES``, so the recovery endpoint reports no
    active session — which is true, and on its own reads to a browser as "start
    over". ``completion_state`` is how it tells "you never finished" apart from
    "your Career DNA is built".
    """
    session = await _get_session(session_id)
    if not session:
        raise ValueError(f"Session {session_id} not found")
    extraction_ready = session.get("extraction_ready", False)
    status = session["status"]
    if status == "active" and extraction_ready:
        status = "ready_to_complete"
    completion_state, completion_error_reason = _completion_state(session_id, session)
    return {
        "session_id": session_id,
        "person_id": session["person_id"],
        "turn_count": session["turn_count"],
        "phase": _discovery_phase(session["turn_count"]),
        "min_turns": MIN_TURNS,
        "max_turns": _planned_questions(session),
        "planned_questions": _planned_questions(session),
        "status": status,
        "extraction_ready": extraction_ready,
        "can_complete": session["turn_count"] >= MIN_TURNS,
        "completion_state": completion_state,
        "completion_error_reason": completion_error_reason,
    }


async def erase_person_sessions(person_id: str) -> int:
    """Remove shared and local discovery state for one erased identity."""
    session_ids = {
        session_id
        for session_id, session in list(_sessions.items())
        if session.get("person_id") == person_id
    }
    redis_client = _get_redis()
    person_key = _person_session_key(person_id)
    if redis_client is not None:
        try:
            session_ids.update(await redis_client.smembers(person_key))
            start_keys = set(
                await redis_client.smembers(_person_start_index_key(person_id))
            )
        except Exception as exc:
            raise DiscoverySessionStoreUnavailable(
                "discovery sessions could not be erased"
            ) from exc
    for session_id in session_ids:
        async with _get_session_lock(session_id):
            _sessions.pop(session_id, None)
        _session_locks.pop(session_id, None)
        for key, task in list(_message_tasks.items()):
            if key[0] == session_id:
                task.cancel()
                _message_tasks.pop(key, None)
        completion_task = _completion_tasks.pop(session_id, None)
        if completion_task is not None:
            completion_task.cancel()
    if redis_client is not None:
        try:
            # Session IDs, replay records, and indexes predate Redis Cluster
            # hash tags and can occupy different slots.  Keep the indexes until
            # last so a failed pass remains discoverable and retryable.
            keys = [
                *sorted(_session_key(session_id) for session_id in session_ids),
                *sorted(start_keys),
                person_key,
                _person_start_index_key(person_id),
            ]
            for key in dict.fromkeys(keys):
                await redis_client.delete(key)
        except Exception as exc:
            raise DiscoverySessionStoreUnavailable(
                "discovery sessions could not be erased"
            ) from exc
    for request_key in list(_start_requests):
        if request_key[0] == person_id:
            _start_requests.pop(request_key, None)
    return len(session_ids)


async def _load_canonical_summary(person_id: str) -> str:
    """Load trusted Career DNA context; caller-supplied summaries are never used."""
    from ..graph.queries.profile import PersonNotFoundError, get_career_narrative

    try:
        # Prose, not the structured dump: this becomes the system prompt the
        # coach reasons over, and it cannot ask about a role it cannot find.
        narrative = await get_career_narrative(person_id, lossless=False)
    except PersonNotFoundError:
        return ""
    return narrative.strip() if isinstance(narrative, str) else ""


def _deep_merge_lossless(existing: Any, incoming: Any) -> Any:
    if isinstance(existing, dict) and isinstance(incoming, dict):
        merged = {key: value for key, value in existing.items()}
        for key, value in incoming.items():
            merged[key] = (
                _deep_merge_lossless(merged[key], value)
                if key in merged
                else value
            )
        return merged
    if isinstance(existing, list) and isinstance(incoming, list):
        merged = list(existing)
        serialized = {
            json.dumps(item, ensure_ascii=True, sort_keys=True)
            for item in merged
        }
        for item in incoming:
            marker = json.dumps(item, ensure_ascii=True, sort_keys=True)
            if marker not in serialized:
                merged.append(item)
                serialized.add(marker)
        return merged
    return incoming


async def _persist_onboarding_evidence(
    person_id: str,
    onboarding_answers: dict[str, Any],
) -> None:
    """Deep-merge current answers and retain every exact submitted envelope."""
    evidence_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"career-dna:discovery-onboarding:{person_id}",
        )
    )
    rows = await run_query(
        """
        MATCH (:Person {id: $person_id})-[:HAS_ADDITIONAL_EVIDENCE]->
              (ae:AdditionalEvidence {id: $evidence_id})
        RETURN ae.data_json AS data_json, ae.history_json AS history_json
        """,
        {"person_id": person_id, "evidence_id": evidence_id},
    )
    existing_answers: dict[str, Any] = {}
    history: list[dict[str, Any]] = []
    if rows:
        try:
            decoded = json.loads(rows[0].get("data_json") or "{}")
            if isinstance(decoded, dict):
                existing_answers = decoded
        except (TypeError, json.JSONDecodeError):
            existing_answers = {}
        try:
            decoded_history = json.loads(rows[0].get("history_json") or "[]")
            if isinstance(decoded_history, list):
                history = [
                    item for item in decoded_history if isinstance(item, dict)
                ]
        except (TypeError, json.JSONDecodeError):
            history = []

    exact_submission = json.loads(
        json.dumps(onboarding_answers, ensure_ascii=True, sort_keys=True)
    )
    submission_marker = json.dumps(
        exact_submission,
        ensure_ascii=True,
        sort_keys=True,
    )
    existing_markers = {
        json.dumps(item, ensure_ascii=True, sort_keys=True)
        for item in history
    }
    if submission_marker not in existing_markers:
        history.append(exact_submission)

    merged_answers = _deep_merge_lossless(existing_answers, exact_submission)
    data_json = json.dumps(merged_answers, ensure_ascii=True, sort_keys=True)
    history_json = json.dumps(history, ensure_ascii=True, sort_keys=True)
    await run_write_batch([(
        """
        MERGE (p:Person {id: $person_id})
        MERGE (ae:AdditionalEvidence {id: $evidence_id})
          ON CREATE SET ae.created_at = datetime()
        SET ae.person_id = $person_id,
            ae.category = 'onboarding_answers',
            ae.reason = 'user_provided_miscellaneous',
            ae.text = '',
            ae.data_json = $data_json,
            ae.history_json = $history_json,
            ae.data_hash = $data_hash,
            ae.source = 'discovery_onboarding',
            ae.assertion_status = 'user_asserted',
            ae.provenance = 'explicit_onboarding_input',
            ae.profile_eligible = false,
            ae.resume_eligible = false,
            ae.schema_version = 1,
            ae.updated_at = datetime()
        MERGE (p)-[has_evidence:HAS_ADDITIONAL_EVIDENCE]->(ae)
        SET has_evidence.source = 'discovery_onboarding'
        """,
        {
            "person_id": person_id,
            "evidence_id": evidence_id,
            "data_json": data_json,
            "history_json": history_json,
            "data_hash": str(uuid.uuid5(uuid.NAMESPACE_URL, data_json)),
        },
    )])


async def _persist_discovery_answer(
    person_id: str,
    session_id: str,
    turn_index: int,
    user_message: str,
    *,
    request_id: str | None = None,
    question: str = "",
) -> str:
    """Persist an exact answer under a deterministic idempotency identity."""
    message = user_message
    if request_id:
        identity = f"request:{request_id}"
    else:
        message_hash = hashlib.sha256(message.encode()).hexdigest()
        identity = f"turn:{turn_index}:message:{message_hash}"
    evidence_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"career-dna:discovery-answer:{person_id}:{session_id}:{identity}",
        )
    )
    payload = {
        "session_id": session_id,
        "turn_index": turn_index,
        "question": question,
        "message": message,
        "request_id": request_id,
    }
    interaction_event_id = await episodic_memory.write_event(
        person_id=person_id,
        turn_type="discovery_answer",
        content={
            "schema_version": 1,
            "provenance": "user_asserted",
            "question": question,
            "message": message,
            "turn_index": turn_index,
            # Keep every authored attempt in the durable ledger, but do not
            # treat unstructured or abandoned text as a profile fact. Only the
            # validated extraction from an accepted discovery transcript may
            # populate Career DNA pages.
            "profile_eligible": False,
            "resume_eligible": False,
        },
        session_id=session_id,
        surface="discovery",
        source="user",
        idempotency_key=(
            f"discovery:{request_id}"
            if request_id
            else f"discovery:{identity}"
        ),
    )
    data_json = json.dumps(payload, ensure_ascii=True, sort_keys=True)
    data_hash = str(uuid.uuid5(uuid.NAMESPACE_URL, data_json))
    try:
        write_results = await run_write_batch([(
            """
            MERGE (p:Person {id: $person_id})
            MERGE (ae:AdditionalEvidence {id: $evidence_id})
              ON CREATE SET ae.created_at = datetime(),
                            ae.person_id = $person_id,
                            ae.category = 'discovery_user_answer',
                            ae.reason = 'user_provided_miscellaneous',
                            ae.text = $message,
                            ae.data_json = $data_json,
                            ae.data_hash = $data_hash,
                            ae.source = 'discovery_chat',
                            ae.session_id = $session_id,
                            ae.turn_index = $turn_index,
                            ae.request_id = $request_id,
                            ae.source_interaction_id = $interaction_event_id,
                            ae.assertion_status = 'user_asserted',
                            ae.profile_eligible = false,
                            ae.resume_eligible = false,
                            ae.schema_version = 1
            WITH p, ae
            WHERE ae.person_id = $person_id AND ae.data_hash = $data_hash
            SET ae.updated_at = datetime()
            MERGE (p)-[has_evidence:HAS_ADDITIONAL_EVIDENCE]->(ae)
            SET has_evidence.source = 'discovery_chat'
            RETURN ae.id AS evidence_id, ae.data_hash AS data_hash
            """,
            {
                "person_id": person_id,
                "evidence_id": evidence_id,
                "message": message,
                "data_json": data_json,
                "data_hash": data_hash,
                "session_id": session_id,
                "turn_index": turn_index,
                "request_id": request_id,
                "interaction_event_id": interaction_event_id,
            },
        )])
    except Exception as exc:
        # PostgreSQL is the immutable interaction ledger. At this point the
        # exact answer is durable even if the non-profile graph audit copy or
        # the subsequent AI response is temporarily unavailable.
        raise DiscoveryAnswerStoredError(
            "answer stored; discovery evidence projection failed"
        ) from exc
    rows = write_results[0] if write_results else []
    if not rows:
        raise ValueError("request_id was already used for a different answer")
    return interaction_event_id


async def _record_discovery_answer_accepted(
    person_id: str,
    session_id: str,
    turn_index: int,
    user_message: str,
    *,
    question: str,
    source_interaction_id: str | None,
) -> None:
    """Mark a raw answer reusable only after its discovery turn is accepted."""
    # Lightweight test doubles and pre-ledger legacy sessions have no source
    # event. They cannot create a trustworthy acceptance link.
    if not source_interaction_id:
        return
    try:
        await episodic_memory.write_event(
            person_id=person_id,
            turn_type="discovery_answer_accepted",
            content={
                "schema_version": 1,
                "provenance": "user_asserted",
                "question": question,
                "message": user_message,
                "turn_index": turn_index,
                "source_interaction_id": source_interaction_id,
                "coaching_eligible": True,
                "profile_eligible": False,
                "resume_eligible": False,
            },
            session_id=session_id,
            surface="discovery",
            source="user",
            idempotency_key=f"discovery-accepted:{source_interaction_id}",
        )
    except Exception as exc:
        raise DiscoveryAnswerStoredError(
            "answer stored; discovery acceptance marker failed"
        ) from exc


async def _record_discovery_answer_retracted(
    person_id: str,
    session_id: str,
    turn_index: int,
    *,
    source_interaction_id: str | None,
) -> None:
    """Append a marker so a redone answer is excluded from future recall."""
    if not source_interaction_id:
        return
    await episodic_memory.write_event(
        person_id=person_id,
        turn_type="discovery_answer_retracted",
        content={
            "schema_version": 1,
            "turn_index": turn_index,
            "source_interaction_id": source_interaction_id,
            "coaching_eligible": False,
            "profile_eligible": False,
            "resume_eligible": False,
        },
        session_id=session_id,
        surface="discovery",
        source="user",
        idempotency_key=f"discovery-retracted:{source_interaction_id}",
    )


async def _delete_discovery_answer(
    person_id: str,
    session_id: str,
    turn_index: int,
) -> None:
    """Retract answers for a turn only when the user explicitly requests redo."""
    await run_write_batch([(
        """
        MATCH (ae:AdditionalEvidence {
          person_id: $person_id,
          source: 'discovery_chat',
          session_id: $session_id,
          turn_index: $turn_index
        })
        DETACH DELETE ae
        """,
        {
            "person_id": person_id,
            "session_id": session_id,
            "turn_index": turn_index,
        },
    )])


# ── Graph writes ──────────────────────────────────────────────────────────────

def _response_usage(response: Any, *, stage: str) -> dict[str, Any]:
    metadata = response.metadata or {}
    return {
        "stage": stage,
        "provider": response.provider,
        "model": response.model,
        "input_tokens": response.input_tokens,
        "output_tokens": response.output_tokens,
        "total_tokens": response.total_tokens,
        "estimated_cost_usd": float(metadata.get("estimated_cost_usd") or 0.0),
        "usage_source": metadata.get("usage_source", "provider"),
        "usage_estimated": bool(metadata.get("usage_estimated", False)),
    }


def _summarize_usage(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "providers": sorted({str(record["provider"]) for record in records}),
        "models": sorted({str(record["model"]) for record in records}),
        "calls": len(records),
        "input_tokens": sum(int(record["input_tokens"]) for record in records),
        "output_tokens": sum(int(record["output_tokens"]) for record in records),
        "total_tokens": sum(int(record["total_tokens"]) for record in records),
        "estimated_cost_usd": round(
            sum(float(record["estimated_cost_usd"]) for record in records), 10
        ),
        "usage_estimated": any(bool(record["usage_estimated"]) for record in records),
    }


def _completed_usage(
    records: list[dict[str, Any]], extraction_usage: dict[str, Any]
) -> dict[str, Any]:
    discovery_records = [record for record in records if record["stage"] == "discovery"]
    extraction_records = [
        record for record in records if record["stage"] == "extraction"
    ]
    if len(extraction_records) > 1:
        extraction_result = {
            **_summarize_usage(extraction_records),
            "stage": "extraction",
            "provider": extraction_usage["provider"],
            "model": extraction_usage["model"],
        }
    else:
        extraction_result = extraction_usage
    return {
        "discovery": _summarize_usage(discovery_records),
        "extraction": extraction_result,
        "total": _summarize_usage(records),
    }


def _unrecorded_usage(stage: str) -> dict[str, Any]:
    """Usage for a call that never produced a billable response."""
    return {
        "stage": stage,
        "provider": "",
        "model": "",
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "usage_source": "unavailable",
        "usage_estimated": False,
    }


def _usage_after_failed_extraction_call(session: dict[str, Any]) -> dict[str, Any]:
    """Usage totals when the extraction call itself never came back."""
    records = session.get("ai_usage", [])
    extraction_records = [
        record for record in records if record.get("stage") == "extraction"
    ]
    return _completed_usage(
        records,
        extraction_records[-1]
        if extraction_records
        else _unrecorded_usage("extraction"),
    )


def _extraction_error_result(
    *,
    session_id: str,
    raw: str,
    usage_result: dict[str, Any],
    reason: str,
    detail: str | None = None,
) -> dict[str, Any]:
    result = {
        "status": "error",
        "reason": reason,
        "session_id": session_id,
        "raw": raw[:300],
        "tokens_used": usage_result["total"]["total_tokens"],
        "estimated_cost_usd": usage_result["total"]["estimated_cost_usd"],
        "ai_usage": usage_result,
    }
    if detail:
        result["detail"] = detail[:300]
    return result


_DISCOVERY_OBJECT_SCHEMAS: dict[str, dict[str, tuple[str, set[str] | None]]] = {
    "goals": {
        "target_role": ("string", None),
        "direction_status": ("enum", {"decided", "undecided"}),
        "target_timeline_months": ("nonnegative_integer_or_null", None),
        "target_industries": ("string_list", None),
        "target_companies": ("string_list", None),
        "target_locations": ("string_list", None),
        "salary_floor_inr": ("nonnegative_integer_or_null", None),
        "salary_floor_usd": ("nonnegative_integer_or_null", None),
    },
    "motivators": {
        "primary": ("string_list", None),
        "drains": ("string_list", None),
        "mission_driven": ("boolean", None),
        "growth_vs_stability": (
            "enum",
            {"growth", "stability", "balanced"},
        ),
    },
    "work_style": {
        "collaboration": (
            "enum",
            {"solo", "small_team", "large_team", "mixed"},
        ),
        "structure": ("enum", {"high_structure", "ambiguous", "mixed"}),
        "pace": ("enum", {"fast", "steady", "flexible"}),
        "leadership_appetite": (
            "enum",
            {"ic", "manager", "executive", "flexible"},
        ),
        "remote_preference": (
            "enum",
            {"remote", "hybrid", "onsite", "flexible"},
        ),
    },
    "constraints": {
        "location_locked": ("boolean", None),
        "locations": ("string_list", None),
        "open_to_relocation": ("boolean", None),
        "notice_period_days": ("nonnegative_integer_or_null", None),
        "industry_exclusions": ("string_list", None),
    },
    "compensation": {
        "current_lpa": ("nonnegative_integer_or_null", None),
        "current_role_start_lpa": ("nonnegative_integer_or_null", None),
    },
}

_DISCOVERY_TOP_LEVEL_FIELDS = {
    *_DISCOVERY_OBJECT_SCHEMAS,
    "risk_tolerance",
    "hidden_strengths",
    "defining_story",
    "evidence",
    "confidence",
}

_DISCOVERY_EVIDENCE_FIELDS = {
    "source_interaction_id",
    "quote",
}


def _validate_discovery_extraction(data: dict[str, Any]) -> dict[str, Any]:
    unexpected = sorted(set(data) - _DISCOVERY_TOP_LEVEL_FIELDS)
    if unexpected:
        raise ProviderResponseError(
            f"Discovery extraction has unexpected fields: {', '.join(unexpected)}"
        )

    validated: dict[str, Any] = {}
    for field, schema in _DISCOVERY_OBJECT_SCHEMAS.items():
        if field not in data:
            continue
        value = data[field]
        if not isinstance(value, dict):
            raise ProviderResponseError(f"{field} must be a JSON object")
        extra_fields = sorted(set(value) - set(schema))
        if extra_fields:
            raise ProviderResponseError(
                f"{field} has unexpected fields: {', '.join(extra_fields)}"
            )
        validated[field] = {
            key: _validate_discovery_value(
                nested_value,
                kind=kind,
                choices=choices,
                path=f"{field}.{key}",
            )
            for key, nested_value in value.items()
            for kind, choices in [schema[key]]
        }

    if "risk_tolerance" in data:
        validated["risk_tolerance"] = _validate_discovery_value(
            data["risk_tolerance"],
            kind="enum",
            choices={"low", "medium", "high"},
            path="risk_tolerance",
        )
    if "hidden_strengths" in data:
        validated["hidden_strengths"] = _validate_discovery_value(
            data["hidden_strengths"],
            kind="string_list",
            choices=None,
            path="hidden_strengths",
        )
    if "defining_story" in data:
        validated["defining_story"] = _validate_discovery_value(
            data["defining_story"],
            kind="string",
            choices=None,
            path="defining_story",
        )
    if "evidence" in data:
        validated["evidence"] = _validate_discovery_evidence_shape(
            data["evidence"]
        )
    if "confidence" in data:
        validated["confidence"] = _validate_discovery_value(
            data["confidence"],
            kind="confidence",
            choices=None,
            path="confidence",
        )

    has_career_data = any(
        _contains_discovery_information(value)
        for key, value in validated.items()
        if key not in {"confidence", "evidence"}
    )
    if not has_career_data:
        raise ProviderResponseError(
            "Discovery extraction must contain at least one career intelligence field"
        )
    return validated


def _validate_discovery_evidence_shape(value: Any) -> dict[str, dict[str, str]]:
    if not isinstance(value, dict):
        raise ProviderResponseError("evidence must be a JSON object")
    validated: dict[str, dict[str, str]] = {}
    for raw_path, raw_record in value.items():
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ProviderResponseError("evidence paths must be non-empty strings")
        if raw_path != raw_path.strip():
            raise ProviderResponseError("evidence paths must not contain outer whitespace")
        if not isinstance(raw_record, dict):
            raise ProviderResponseError(
                f"evidence.{raw_path} must be a JSON object"
            )
        unexpected = sorted(set(raw_record) - _DISCOVERY_EVIDENCE_FIELDS)
        missing = sorted(_DISCOVERY_EVIDENCE_FIELDS - set(raw_record))
        if unexpected or missing:
            raise ProviderResponseError(
                f"evidence.{raw_path} must contain exactly "
                "source_interaction_id and quote"
            )
        source_id = raw_record["source_interaction_id"]
        quote = raw_record["quote"]
        if (
            not isinstance(source_id, str)
            or not source_id.strip()
            or source_id != source_id.strip()
            or len(source_id) > 200
        ):
            raise ProviderResponseError(
                f"evidence.{raw_path}.source_interaction_id is invalid"
            )
        if not isinstance(quote, str) or not quote.strip():
            raise ProviderResponseError(
                f"evidence.{raw_path}.quote must be a non-empty string"
            )
        validated[raw_path] = {
            "source_interaction_id": source_id,
            "quote": quote,
        }
    return validated


def _fact_evidence_values(path: str, value: Any) -> dict[str, Any]:
    if value is None or value in ("", [], {}):
        return {}
    if isinstance(value, list):
        return {
            nested_path: nested_value
            for index, item in enumerate(value)
            for nested_path, nested_value in _fact_evidence_values(
                f"{path}[{index}]",
                item,
            ).items()
        }
    return {path: value}


def _discovery_fact_evidence_values(data: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for object_name, schema in _DISCOVERY_OBJECT_SCHEMAS.items():
        value = data.get(object_name)
        if not isinstance(value, dict):
            continue
        for field_name in schema:
            if field_name in value:
                values.update(_fact_evidence_values(
                    f"{object_name}.{field_name}",
                    value[field_name],
                ))
    for field_name in ("risk_tolerance", "hidden_strengths", "defining_story"):
        if field_name in data:
            values.update(_fact_evidence_values(field_name, data[field_name]))
    return values


def _discovery_fact_evidence_paths(data: dict[str, Any]) -> list[str]:
    return list(_discovery_fact_evidence_values(data))


def _normalized_evidence_tokens(value: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    words = []
    current = []
    for character in normalized:
        if character.isalnum():
            current.append(character)
        elif current:
            words.append("".join(current))
            current = []
    if current:
        words.append("".join(current))
    return words


def _contains_token_sequence(haystack: list[str], needle: list[str]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    width = len(needle)
    return any(
        haystack[index:index + width] == needle
        for index in range(len(haystack) - width + 1)
    )


def _explicit_integers(quote: str) -> set[int]:
    """Read integers with only unambiguous comma/underscore digit grouping."""
    values: set[int] = set()
    token: list[str] = []
    separators = {",", "_"}

    def commit() -> None:
        if not token:
            return
        candidate = "".join(token).strip(",_")
        token.clear()
        if not candidate or not any(character.isdigit() for character in candidate):
            return
        if "," in candidate and "_" in candidate:
            return
        if "_" in candidate:
            groups = candidate.split("_")
            valid_grouping = all(group and group.isdigit() for group in groups)
        elif "," in candidate:
            groups = candidate.split(",")
            western_grouping = (
                1 <= len(groups[0]) <= 3
                and all(len(group) == 3 for group in groups[1:])
            )
            indian_grouping = (
                len(groups) >= 3
                and 1 <= len(groups[0]) <= 2
                and len(groups[-1]) == 3
                and all(len(group) == 2 for group in groups[1:-1])
            )
            valid_grouping = (
                all(group.isdigit() for group in groups)
                and (western_grouping or indian_grouping)
            )
        else:
            valid_grouping = candidate.isdigit()
        if not valid_grouping:
            return
        try:
            values.add(int(candidate.replace(",", "").replace("_", "")))
        except ValueError:
            pass

    normalized_quote = unicodedata.normalize("NFKC", quote)
    for index, character in enumerate(normalized_quote):
        if character.isdigit():
            token.append(character)
        elif character in separators and token:
            token.append(character)
        elif (
            character == "."
            and index + 1 < len(normalized_quote)
            and normalized_quote[index + 1].isdigit()
        ):
            # Keep a decimal together so neither side can masquerade as an
            # independently asserted integer. The parser below rejects dots.
            token.append(character)
        else:
            commit()
    commit()
    return values


def _evidence_quote_supports_value(value: Any, quote: str) -> bool:
    quote_tokens = _normalized_evidence_tokens(quote)
    if type(value) is bool:
        true_markers = {"yes", "true"}
        false_markers = {"no", "false"}
        present_true = bool(true_markers.intersection(quote_tokens))
        present_false = bool(false_markers.intersection(quote_tokens))
        return (
            present_true and not present_false
            if value
            else present_false and not present_true
        )
    if type(value) is int:
        return value in _explicit_integers(quote)
    if isinstance(value, str):
        return _contains_token_sequence(
            quote_tokens,
            _normalized_evidence_tokens(value),
        )
    return False


# ── Evidence sufficiency ──────────────────────────────────────────────────────
#
# Two different guarantees were being enforced as one, and that is what emptied
# the Career DNA:
#
#   provenance       the quote is genuinely something the user said
#   literal recovery the value appears verbatim inside that quote
#
# Provenance is the property that actually stops fabrication, and it stays
# mandatory for every fact. Literal recovery only makes sense for facts the
# model is asked to COPY. Two fields in this schema are syntheses by definition
# - hidden_strengths is "things not on resume", defining_story is a summarising
# narrative - so they can never satisfy it, and demanding it silently deleted
# them from every extraction. Enum facts are mapped from natural language
# ("a fair amount of ambiguity" -> "ambiguous"), so they are checked against a
# vocabulary the server owns: the mapping stays something this module decides,
# never something the model may assert for itself.

_DISCOVERY_SYNTHESIZED_FACT_FIELDS = frozenset({
    "hidden_strengths",
    "defining_story",
})

# Phrases that license one enum value. A quote must contain one of them (or the
# enum's own wording) before that value is accepted.
_DISCOVERY_ENUM_VOCABULARY: dict[str, dict[str, tuple[str, ...]]] = {
    "goals.direction_status": {
        "decided": (
            "want to", "aiming", "aim", "target", "move into", "next role",
            "become", "decided", "plan to", "looking for",
        ),
        "undecided": (
            "undecided", "not sure", "unsure", "don't know", "do not know",
            "haven't decided", "have not decided", "exploring", "weighing",
            "open to", "figuring out",
        ),
    },
    "motivators.growth_vs_stability": {
        "growth": (
            "growth", "grow", "growing", "learning", "learn", "stretch",
            "progression", "advancement", "levelling up", "leveling up",
        ),
        "stability": (
            "stability", "stable", "secure", "security", "steady",
            "predictable", "consistency",
        ),
        "balanced": ("balanced", "balance", "both", "mix", "mixture", "middle"),
    },
    "work_style.collaboration": {
        "solo": (
            "solo", "alone", "by myself", "on my own", "independently",
            "individually", "own my own work",
        ),
        "small_team": (
            "small team", "small group", "small squad", "tight knit team",
            "tight team", "handful of people", "few people",
        ),
        "large_team": (
            "large team", "big team", "large group", "big group",
            "large organisation", "large organization",
        ),
        "mixed": ("mixed", "mix", "both", "depends", "varies"),
    },
    "work_style.structure": {
        "high_structure": (
            "structure", "structured", "clear process", "clear processes",
            "well defined", "defined process", "clear direction",
            "process driven", "clear expectations",
        ),
        "ambiguous": (
            "ambiguous", "ambiguity", "unstructured", "undefined", "vague",
            "figure it out", "open ended", "uncertainty", "no roadmap",
            "blank slate",
        ),
        "mixed": ("mixed", "mix", "both", "depends", "varies"),
    },
    "work_style.pace": {
        "fast": (
            "fast", "fast moving", "fast paced", "quick", "quickly", "rapid",
            "high speed", "intense", "high tempo",
        ),
        "steady": (
            "steady", "measured", "calm", "consistent", "sustainable", "even",
            "methodical",
        ),
        "flexible": ("flexible", "depends", "varies", "either"),
    },
    "work_style.leadership_appetite": {
        "ic": (
            "individual contributor", "ic", "hands on", "stay technical",
            "technical track", "not manage", "without managing",
            "keep coding", "stay hands on",
        ),
        "manager": (
            "manager", "managing", "management", "lead a team",
            "leading a team", "engineering manager", "team lead",
            "people leadership", "engineering leadership", "manage a team",
        ),
        "executive": (
            "executive", "vp", "vice president", "cto", "director",
            "c level", "head of", "chief",
        ),
        "flexible": ("flexible", "open to either", "either", "depends"),
    },
    "work_style.remote_preference": {
        "remote": (
            "remote", "work from home", "from home", "wfh", "distributed",
            "fully remote",
        ),
        "hybrid": (
            "hybrid", "two days", "three days", "some days", "few days",
            "in office", "split",
        ),
        "onsite": (
            "onsite", "on site", "in the office", "office based",
            "full time in office", "every day in office",
        ),
        "flexible": ("flexible", "depends", "either", "open"),
    },
    "risk_tolerance": {
        "low": (
            "low risk", "cautious", "risk averse", "play it safe", "safe",
            "conservative", "secure", "stability",
        ),
        "medium": (
            "medium", "moderate", "balanced", "some risk", "calculated risk",
            "measured risk",
        ),
        "high": (
            "high risk", "aggressive", "big risk", "comfortable with risk",
            "take risks", "taking risks", "risky", "bet on", "all in",
        ),
    },
}


def _discovery_fact_schema(path: str) -> tuple[str, set[str] | None]:
    """Resolve a fact path such as ``goals.target_industries[0]`` to its kind."""
    base = path.split("[", 1)[0]
    if "." in base:
        object_name, _, field_name = base.partition(".")
        schema = _DISCOVERY_OBJECT_SCHEMAS.get(object_name)
        if schema and field_name in schema:
            return schema[field_name]
        return ("string", None)
    if base == "risk_tolerance":
        return ("enum", {"low", "medium", "high"})
    if base == "hidden_strengths":
        return ("string_list", None)
    return ("string", None)


def _evidence_supports_fact_value(path: str, value: Any, quote: str) -> bool:
    """Decide whether this quote licenses this fact, given the kind of fact.

    The caller has already proved provenance - that ``quote`` appears verbatim
    in an accepted user answer - and that requirement is never relaxed here.
    """
    base_field = path.split("[", 1)[0]
    if base_field in _DISCOVERY_SYNTHESIZED_FACT_FIELDS:
        # Summaries by definition: there is no verbatim form to look for, and
        # the quote they cite has already been proved to be the user's own words.
        return isinstance(value, str) and bool(value.strip())
    kind, _choices = _discovery_fact_schema(path)
    if kind == "enum" and isinstance(value, str):
        if _evidence_quote_supports_value(value, quote):
            return True
        quote_tokens = _normalized_evidence_tokens(quote)
        vocabulary = _DISCOVERY_ENUM_VOCABULARY.get(base_field, {})
        return any(
            _contains_token_sequence(
                quote_tokens,
                _normalized_evidence_tokens(phrase),
            )
            for phrase in vocabulary.get(value, ())
        )
    return _evidence_quote_supports_value(value, quote)


# Distinguishes an absent key from a key explicitly set to null.
_PRESENT = object()


_DISCOVERY_BOOLEAN_LITERALS = {
    "yes": True,
    "true": True,
    "no": False,
    "false": False,
}


# Only this schema kind treats an explicit null as a real, storable value.
_DISCOVERY_NULLABLE_KINDS = {"nonnegative_integer_or_null"}


def _drop_null_optional_facts(data: dict[str, Any]) -> dict[str, Any]:
    """Treat an explicit JSON null as an omitted fact before strict validation.

    The extraction prompt offers null as a way to say "I do not have this fact",
    and the rest of the pipeline already agrees with that reading: a null needs
    no evidence and projects no node. Only the type gate disagreed, so a single
    nulled optional field failed an otherwise well-grounded extraction. Dropping
    a null can add nothing to the graph, so the field and its matching evidence
    entry are removed together, exactly as a malformed boolean already is. Three
    things are deliberately left for the normal validators to reject: a null
    nested inside a list, which is a malformed list rather than an absent fact;
    a null in the one schema kind that stores null; and a null ``evidence``
    object, which must keep failing with its own message.
    """
    def is_null_fact(container: Any, field_name: str, kind: str | None) -> bool:
        return (
            isinstance(container, dict)
            and container.get(field_name, _PRESENT) is None
            and kind not in _DISCOVERY_NULLABLE_KINDS
        )

    null_objects = [
        object_name
        for object_name in _DISCOVERY_OBJECT_SCHEMAS
        if data.get(object_name, _PRESENT) is None
    ]
    null_fields = [
        (object_name, field_name)
        for object_name, schema in _DISCOVERY_OBJECT_SCHEMAS.items()
        for field_name, (kind, _choices) in schema.items()
        if is_null_fact(data.get(object_name), field_name, kind)
    ]
    null_top_level = [
        field_name
        for field_name in ("risk_tolerance", "hidden_strengths", "defining_story")
        if is_null_fact(data, field_name, None)
    ]
    if not (null_objects or null_fields or null_top_level):
        return data

    normalized = copy.deepcopy(data)
    evidence = normalized.get("evidence")

    def discard_evidence(*, exact: str | None = None, prefix: str | None = None) -> None:
        if not isinstance(evidence, dict):
            return
        for path in [
            path
            for path in evidence
            if (exact is not None and path == exact)
            or (prefix is not None and isinstance(path, str) and path.startswith(prefix))
        ]:
            evidence.pop(path)

    for object_name in null_objects:
        normalized.pop(object_name)
        # A null object cannot leave a supported fact behind, so every evidence
        # entry beneath it goes too.
        discard_evidence(prefix=f"{object_name}.")
    for object_name, field_name in null_fields:
        normalized[object_name].pop(field_name)
        discard_evidence(exact=f"{object_name}.{field_name}")
    for field_name in null_top_level:
        normalized.pop(field_name)
        discard_evidence(exact=field_name)
    return normalized


def _normalize_grounded_boolean_literals(
    data: dict[str, Any],
    accepted_interactions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Repair or discard malformed optional booleans before strict validation.

    Providers occasionally serialize a schema boolean as ``"yes"`` or
    ``"false"``. Converting an arbitrary string would turn model interpretation
    into a stored fact, so this repair is deliberately narrower: the value must
    be one exact boolean literal and its evidence must be a verbatim substring of
    the referenced accepted answer that unambiguously supports the same boolean.
    Any other malformed optional boolean and only its matching evidence entry are
    discarded, allowing unrelated grounded facts to complete. Unknown fields,
    unmatched evidence, and an extraction with no surviving facts still fail in
    the normal shape and grounding validators afterward.
    """
    evidence = data.get("evidence")
    if not isinstance(evidence, dict):
        return data

    normalized = copy.deepcopy(data)
    normalized_evidence = normalized["evidence"]
    for object_name, schema in _DISCOVERY_OBJECT_SCHEMAS.items():
        object_value = normalized.get(object_name)
        if not isinstance(object_value, dict):
            continue
        for field_name, (kind, _choices) in schema.items():
            if kind != "boolean" or field_name not in object_value:
                continue
            raw_value = object_value[field_name]
            if type(raw_value) is bool:
                continue
            boolean_value = (
                _DISCOVERY_BOOLEAN_LITERALS.get(
                    unicodedata.normalize("NFKC", raw_value).strip().casefold()
                )
                if isinstance(raw_value, str)
                else None
            )

            path = f"{object_name}.{field_name}"
            evidence_record = normalized_evidence.get(path)
            evidence_supports_value = False
            if boolean_value is not None and isinstance(evidence_record, dict):
                source_id = evidence_record.get("source_interaction_id")
                quote = evidence_record.get("quote")
                accepted = (
                    accepted_interactions.get(source_id)
                    if isinstance(source_id, str)
                    else None
                )
                answer = (
                    accepted.get("message")
                    if isinstance(accepted, dict)
                    else None
                )
                evidence_supports_value = (
                    set(evidence_record) == _DISCOVERY_EVIDENCE_FIELDS
                    and isinstance(source_id, str)
                    and bool(source_id.strip())
                    and source_id == source_id.strip()
                    and len(source_id) <= 200
                    and isinstance(quote, str)
                    and bool(quote.strip())
                    and isinstance(answer, str)
                    and quote in answer
                    and _contains_token_sequence(
                        _normalized_evidence_tokens(answer),
                        _normalized_evidence_tokens(quote),
                    )
                    and _evidence_quote_supports_value(boolean_value, quote)
                )
            if evidence_supports_value:
                object_value[field_name] = boolean_value
            else:
                object_value.pop(field_name)
                normalized_evidence.pop(path, None)
    return normalized


def _admit_supported_discovery_facts_for_completion(
    data: dict[str, Any],
    accepted_interactions: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], bool]:
    """Drop unsupported optional facts from a provider completion candidate.

    The grounding validator remains strict. This completion-only admission step
    makes unsupported optional output lossy instead of fatal: a scalar is
    discarded when its evidence is absent or invalid, and a list is discarded as
    a whole if any member is unsupported. Evidence is removed only for real facts
    of a discarded field, so unknown or otherwise unmatched evidence still
    reaches the strict validator and fails. Invalid evidence shapes and an
    extraction with no supported facts likewise continue to fail validation.
    """
    normalized = _normalize_grounded_boolean_literals(
        _drop_null_optional_facts(data),
        accepted_interactions,
    )
    validated = _validate_discovery_extraction(normalized)
    evidence = validated.get("evidence")
    if not isinstance(evidence, dict):
        return validated, False

    original = copy.deepcopy(validated)

    def evidence_supports_fact(path: str, value: Any) -> bool:
        evidence_record = evidence.get(path)
        if not isinstance(evidence_record, dict):
            return False
        source_id = evidence_record["source_interaction_id"]
        accepted = accepted_interactions.get(source_id)
        answer = accepted.get("message") if isinstance(accepted, dict) else None
        quote = evidence_record["quote"]
        return (
            isinstance(answer, str)
            and quote in answer
            and _evidence_supports_fact_value(path, value, quote)
        )

    def admit_list_members(
        container: dict[str, Any],
        field_name: str,
        path: str,
    ) -> None:
        """Keep the supported members of a list rather than dropping them all.

        Discarding a list whole meant one paraphrased motivator threw away
        every motivator the person gave, and one unsupported hidden strength
        threw away the rest. A list is lossy per member: unsupported entries
        go, supported ones stay, and the field disappears only when nothing in
        it survives. Evidence is renumbered onto the surviving positions so the
        strict validator still sees exactly one entry per remaining fact.
        """
        members = container[field_name]
        kept: list[Any] = []
        renumbered: dict[str, Any] = {}
        for index, member in enumerate(members):
            member_path = f"{path}[{index}]"
            if not evidence_supports_fact(member_path, member):
                continue
            renumbered[f"{path}[{len(kept)}]"] = evidence[member_path]
            kept.append(member)
        for index in range(len(members)):
            evidence.pop(f"{path}[{index}]", None)
        if not kept:
            container.pop(field_name)
            return
        container[field_name] = kept
        evidence.update(renumbered)

    def discard_unsupported_field(
        container: dict[str, Any],
        field_name: str,
        path: str,
    ) -> None:
        if field_name not in container:
            return
        if isinstance(container[field_name], list):
            admit_list_members(container, field_name, path)
            return
        fact_values = _fact_evidence_values(path, container[field_name])
        if not fact_values or all(
            evidence_supports_fact(fact_path, fact_value)
            for fact_path, fact_value in fact_values.items()
        ):
            return
        container.pop(field_name)
        for fact_path in fact_values:
            evidence.pop(fact_path, None)

    for object_name, schema in _DISCOVERY_OBJECT_SCHEMAS.items():
        object_value = validated.get(object_name)
        if not isinstance(object_value, dict):
            continue
        for field_name in schema:
            discard_unsupported_field(
                object_value,
                field_name,
                f"{object_name}.{field_name}",
            )

    for field_name in ("risk_tolerance", "hidden_strengths", "defining_story"):
        discard_unsupported_field(validated, field_name, field_name)

    has_supported_career_data = any(
        _contains_discovery_information(value)
        for key, value in validated.items()
        if key not in {"confidence", "evidence"}
    )
    if not has_supported_career_data:
        # Preserve the strict validator's precise rejection when there is
        # nothing safe to project. No unsupported fact can reach the graph.
        return original, False

    return validated, True


def _validate_grounded_discovery_extraction(
    data: dict[str, Any],
    accepted_interactions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Require exact evidence for every projected discovery fact."""
    data = _normalize_grounded_boolean_literals(
        _drop_null_optional_facts(data),
        accepted_interactions,
    )
    validated = _validate_discovery_extraction(data)
    fact_values = _discovery_fact_evidence_values(validated)
    expected_paths = set(fact_values)
    evidence = validated.get("evidence")
    if not isinstance(evidence, dict):
        raise ProviderResponseError(
            "evidence is required for every populated career fact"
        )

    supplied_paths = set(evidence)
    missing_paths = sorted(expected_paths - supplied_paths)
    unexpected_paths = sorted(supplied_paths - expected_paths)
    if missing_paths:
        raise ProviderResponseError(
            "evidence is missing for: " + ", ".join(missing_paths)
        )
    if unexpected_paths:
        raise ProviderResponseError(
            "evidence has no matching fact for: " + ", ".join(unexpected_paths)
        )

    for path in sorted(expected_paths):
        evidence_record = evidence[path]
        source_id = evidence_record["source_interaction_id"]
        accepted = accepted_interactions.get(source_id)
        if accepted is None:
            raise ProviderResponseError(
                f"evidence.{path} references an unknown accepted interaction"
            )
        answer = accepted.get("message")
        quote = evidence_record["quote"]
        if not isinstance(answer, str) or quote not in answer:
            raise ProviderResponseError(
                f"evidence.{path}.quote is not verbatim in the accepted answer"
            )
        if not _evidence_supports_fact_value(path, fact_values[path], quote):
            raise ProviderResponseError(
                f"evidence.{path}.quote does not contain the extracted value"
            )
    return validated


def _contains_discovery_information(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(_contains_discovery_information(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_discovery_information(item) for item in value)
    return True


def _validate_discovery_value(
    value: Any,
    *,
    kind: str,
    choices: set[str] | None,
    path: str,
) -> Any:
    if kind == "string":
        if not isinstance(value, str):
            raise ProviderResponseError(f"{path} must be a string")
        return value.strip()
    if kind == "string_list":
        if not isinstance(value, list):
            raise ProviderResponseError(f"{path} must be a list of strings")
        normalized = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ProviderResponseError(
                    f"{path} must contain only non-empty strings"
                )
            normalized.append(item.strip())
        return normalized
    if kind == "boolean":
        if type(value) is not bool:
            raise ProviderResponseError(f"{path} must be a boolean")
        return value
    if kind == "nonnegative_integer_or_null":
        if value is None:
            return None
        if type(value) is not int or value < 0:
            raise ProviderResponseError(
                f"{path} must be a non-negative integer or null"
            )
        return value
    if kind == "enum":
        if not isinstance(value, str) or choices is None or value not in choices:
            allowed = ", ".join(sorted(choices or set()))
            raise ProviderResponseError(f"{path} must be one of: {allowed}")
        return value
    if kind == "confidence":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ProviderResponseError("confidence must be a finite number from 0 to 1")
        normalized = float(value)
        if not math.isfinite(normalized) or normalized < 0 or normalized > 1:
            raise ProviderResponseError("confidence must be a finite number from 0 to 1")
        return normalized
    raise ProviderResponseError(f"Unsupported discovery schema type for {path}")


async def _write_discovery_to_graph(
    person_id: str,
    data: dict,
    session_id: str,
    *,
    onboarding_answers: dict[str, Any] | None = None,
    accepted_interactions: dict[str, dict[str, Any]],
) -> None:
    """Atomically replace discovery-owned facts with one grounded snapshot."""

    # This is deliberately repeated at the graph boundary. A caller must not be
    # able to bypass the provider-response validation (or replay a legacy cached
    # extraction) and project an unsupported fact into Career DNA.
    data = _validate_grounded_discovery_extraction(
        data,
        accepted_interactions,
    )
    confidence = data.get("confidence")
    evidence = data["evidence"]
    # A completed discovery session is a replacement snapshot, not a patch.
    # Remove only nodes owned by the discovery projection, then recreate the
    # current grounded snapshot in this same Neo4j transaction. Phase-1 and
    # resume-owned nodes have different sources and remain untouched.
    graph_statements: list[tuple[str, dict[str, Any] | None]] = [(
        """
        MATCH (p:Person {id: $person_id})-[rel]->(node)
        WHERE node.person_id = $person_id
          AND node.source = 'discovery_chat'
          AND (
            (type(rel) = 'HAS_GOAL' AND 'Goal' IN labels(node)) OR
            (type(rel) = 'HAS_MOTIVATOR' AND 'Motivator' IN labels(node)) OR
            (type(rel) = 'HAS_WORK_STYLE' AND 'WorkStyle' IN labels(node)) OR
            (type(rel) = 'HAS_CONSTRAINT' AND 'Constraint' IN labels(node)) OR
            (type(rel) = 'HAS_COMPENSATION' AND 'Compensation' IN labels(node)) OR
            (type(rel) = 'HAS_HIDDEN_STRENGTH' AND 'HiddenStrength' IN labels(node)) OR
            (type(rel) = 'HAS_DEFINING_STORY' AND 'DefiningStory' IN labels(node))
          )
        WITH DISTINCT node
        DETACH DELETE node
        """,
        {"person_id": person_id},
    )]
    goals = data.get("goals") if isinstance(data.get("goals"), dict) else {}
    motivators = data.get("motivators") if isinstance(data.get("motivators"), dict) else {}
    work_style = data.get("work_style") if isinstance(data.get("work_style"), dict) else {}
    constraints = data.get("constraints") if isinstance(data.get("constraints"), dict) else {}

    goal_properties = _mapped_properties(
        goals,
        {
            "target_role": "target_role",
            "direction_status": "direction_status",
            "target_timeline_months": "target_timeline_months",
            "target_industries": "target_industries",
            "target_companies": "target_companies",
            "target_locations": "target_locations",
            "salary_floor_inr": "salary_floor_inr",
            "salary_floor_usd": "salary_floor_usd",
        },
    )
    if _has_information(goal_properties):
        _append_discovery_singleton(
            graph_statements,
            label="Goal",
            relationship="HAS_GOAL",
            variable="g",
            person_id=person_id,
            session_id=session_id,
            confidence=confidence,
            evidence=_discovery_evidence_subset(
                evidence,
                prefixes=("goals.",),
            ),
            properties=goal_properties,
        )

    motivator_properties = _mapped_properties(
        motivators,
        {
            "primary": "primary_drivers",
            "drains": "drains",
            "mission_driven": "mission_driven",
            "growth_vs_stability": "growth_vs_stability",
        },
    )
    if _has_information(motivator_properties):
        _append_discovery_singleton(
            graph_statements,
            label="Motivator",
            relationship="HAS_MOTIVATOR",
            variable="m",
            person_id=person_id,
            session_id=session_id,
            confidence=confidence,
            evidence=_discovery_evidence_subset(
                evidence,
                prefixes=("motivators.",),
            ),
            properties=motivator_properties,
        )

    work_style_properties = _mapped_properties(
        work_style,
        {
            "collaboration": "collaboration",
            "structure": "structure",
            "pace": "pace",
            "leadership_appetite": "leadership_appetite",
            "remote_preference": "remote_preference",
        },
    )
    if "risk_tolerance" in data and data["risk_tolerance"] is not None:
        work_style_properties["risk_tolerance"] = data["risk_tolerance"]
    if _has_information(work_style_properties):
        _append_discovery_singleton(
            graph_statements,
            label="WorkStyle",
            relationship="HAS_WORK_STYLE",
            variable="ws",
            person_id=person_id,
            session_id=session_id,
            confidence=confidence,
            evidence=_discovery_evidence_subset(
                evidence,
                exact_paths=("risk_tolerance",),
                prefixes=("work_style.",),
            ),
            properties=work_style_properties,
        )

    compensation = (
        data.get("compensation") if isinstance(data.get("compensation"), dict) else {}
    )
    compensation_properties = _mapped_properties(
        compensation,
        {
            "current_lpa": "current_lpa",
            "current_role_start_lpa": "current_role_start_lpa",
        },
    )
    if _has_information(compensation_properties):
        _append_discovery_singleton(
            graph_statements,
            label="Compensation",
            relationship="HAS_COMPENSATION",
            variable="pay",
            person_id=person_id,
            session_id=session_id,
            confidence=confidence,
            evidence=_discovery_evidence_subset(
                evidence,
                prefixes=("compensation.",),
            ),
            properties=compensation_properties,
        )

    constraint_properties = _mapped_properties(
        constraints,
        {
            "location_locked": "location_locked",
            "locations": "locations",
            "open_to_relocation": "open_to_relocation",
            "notice_period_days": "notice_period_days",
            "industry_exclusions": "industry_exclusions",
        },
    )
    if _has_information(constraint_properties):
        _append_discovery_singleton(
            graph_statements,
            label="Constraint",
            relationship="HAS_CONSTRAINT",
            variable="c",
            person_id=person_id,
            session_id=session_id,
            confidence=confidence,
            evidence=_discovery_evidence_subset(
                evidence,
                prefixes=("constraints.",),
            ),
            properties=constraint_properties,
        )

    for strength_index, strength in enumerate(data.get("hidden_strengths") or []):
        if not isinstance(strength, str) or not strength.strip():
            continue
        strength_path = f"hidden_strengths[{strength_index}]"
        properties = {
            "person_id": person_id,
            "description": strength,
            **_discovery_metadata(
                session_id,
                confidence,
                evidence=_discovery_evidence_subset(
                    evidence,
                    exact_paths=(strength_path,),
                ),
            ),
        }
        graph_statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (hs:HiddenStrength {
              person_id: $person_id,
              source: 'discovery_chat',
              description: $description
            })
            SET hs = $properties,
                hs.created_at = datetime(),
                hs.updated_at = datetime()
            MERGE (p)-[:HAS_HIDDEN_STRENGTH]->(hs)
            """,
            {
                "person_id": person_id,
                "description": strength,
                "properties": properties,
            },
        ))

    defining_story = data.get("defining_story")
    if isinstance(defining_story, str) and defining_story.strip():
        properties = {
            "person_id": person_id,
            "story": defining_story,
            **_discovery_metadata(
                session_id,
                confidence,
                evidence=_discovery_evidence_subset(
                    evidence,
                    exact_paths=("defining_story",),
                ),
            ),
        }
        graph_statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (ds:DefiningStory {
              person_id: $person_id,
              source: 'discovery_chat'
            })
            SET ds = $properties,
                ds.created_at = datetime(),
                ds.updated_at = datetime()
            MERGE (p)-[:HAS_DEFINING_STORY]->(ds)
            """,
            {
                "person_id": person_id,
                "properties": properties,
            },
        ))

    await run_write_batch(graph_statements)


def _mapped_properties(source: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    return {
        destination: source[source_key]
        for source_key, destination in mapping.items()
        if source_key in source
        and _contains_discovery_information(source[source_key])
    }


def _has_information(properties: dict[str, Any]) -> bool:
    return any(value not in (None, "", [], {}) for value in properties.values())


def _discovery_evidence_subset(
    evidence: dict[str, dict[str, str]],
    *,
    exact_paths: tuple[str, ...] = (),
    prefixes: tuple[str, ...] = (),
) -> dict[str, dict[str, str]]:
    """Select the fact-level evidence owned by one projected graph node."""
    selected = {
        path: dict(record)
        for path, record in evidence.items()
        if path in exact_paths or any(path.startswith(prefix) for prefix in prefixes)
    }
    return dict(sorted(selected.items()))


def _discovery_metadata(
    session_id: str,
    confidence: Any,
    *,
    evidence: dict[str, dict[str, str]],
) -> dict[str, Any]:
    if not evidence:
        raise ProviderResponseError(
            "A projected discovery node must have grounded fact evidence"
        )
    source_interaction_ids = list(dict.fromkeys(
        record["source_interaction_id"]
        for record in evidence.values()
    ))
    metadata: dict[str, Any] = {
        "source": "discovery_chat",
        "session_id": session_id,
        "schema_version": 3,
        "assertion_status": "grounded_ai_extracted",
        "profile_eligible": True,
        "resume_eligible": False,
        "grounding_version": 1,
        "source_interaction_ids": source_interaction_ids,
        "evidence_json": json.dumps(
            evidence,
            ensure_ascii=True,
            sort_keys=True,
        ),
    }
    if confidence is not None:
        metadata["confidence"] = confidence
    return metadata


def _append_discovery_singleton(
    graph_statements: list[tuple[str, dict[str, Any] | None]],
    *,
    label: str,
    relationship: str,
    variable: str,
    person_id: str,
    session_id: str,
    confidence: Any,
    evidence: dict[str, dict[str, str]],
    properties: dict[str, Any],
) -> None:
    node_properties = {
        "person_id": person_id,
        **properties,
        **_discovery_metadata(
            session_id,
            confidence,
            evidence=evidence,
        ),
    }
    graph_statements.append((
        f"""
        MERGE (p:Person {{id: $person_id}})
        MERGE ({variable}:{label} {{
          person_id: $person_id,
          source: 'discovery_chat'
        }})
        SET {variable} = $properties,
            {variable}.created_at = datetime(),
            {variable}.updated_at = datetime()
        MERGE (p)-[:{relationship}]->({variable})
        """,
        {
            "person_id": person_id,
            "properties": node_properties,
        },
    ))


async def redo_last_question(
    session_id: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Remove the last user+assistant exchange and return the previous question.

    Redo uses the same durable session record as start, message, and complete,
    so it remains consistent across workers and rolling deployments.
    """
    async with _get_session_lock(session_id):
        session = await _get_session(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found or expired")
        if session["status"] not in {"active", "ready_to_complete"}:
            raise ValueError(f"Session {session_id} is {session['status']}")

        # Redo mutates person-scoped discovery state, so it must obey the same
        # durable erasure barrier as send_message() and complete_discovery().
        async with semantic_memory.person_ingestion_guard(
            session["person_id"],
            expected_identity_epoch=_session_identity_epoch(session),
        ):
            session = await _get_session(session_id)
            if not session:
                raise ValueError(f"Session {session_id} not found or expired")
            if request_id:
                cached = session.get("redo_results", {}).get(request_id)
                if isinstance(cached, dict):
                    source_interaction_id = session.get(
                        "redo_source_interactions", {}
                    ).get(request_id)
                    await _delete_discovery_answer(
                        session["person_id"],
                        session_id,
                        max(0, int(cached.get("turn") or 0)),
                    )
                    await _record_discovery_answer_retracted(
                        session["person_id"],
                        session_id,
                        max(0, int(cached.get("turn") or 0)),
                        source_interaction_id=source_interaction_id,
                    )
                    return cached
            if session["status"] not in {"active", "ready_to_complete"}:
                raise ValueError(f"Session {session_id} is {session['status']}")
            session = copy.deepcopy(session)
            msgs = session["messages"]
            # Initial exchange plus at least one user/assistant pair is required.
            if len(msgs) < 4:
                raise ValueError("No previous answer to redo")

            removed_answer = ""
            removed_turn_index = max(0, session["turn_count"] - 1)
            removed_source_interaction_id = session.get(
                "accepted_interactions", {}
            ).get(str(removed_turn_index))
            if msgs[-1]["role"] == "assistant" and msgs[-2]["role"] == "user":
                removed_answer = str(msgs[-2].get("content") or "")
                msgs = msgs[:-2]
            session["messages"] = msgs
            session["turn_count"] = max(1, session["turn_count"] - 1)
            session["extraction_ready"] = False
            session["status"] = "active"
            session.setdefault("accepted_interactions", {}).pop(
                str(removed_turn_index),
                None,
            )
            # A previous completion attempt may have successfully extracted a
            # payload before the graph write failed. Once the user changes an
            # answer that extraction is stale and must never be reused.
            # Every key the completion bookkeeping writes has to go with it.
            # Leaving one behind makes a repaired session report the failure it
            # already recovered from.
            for completion_key in (
                "completion_extraction",
                "completion_extraction_usage",
                "completion_result",
                "last_completion_error",
                "completion_error_reason",
                "completion_in_progress",
                "completion_started_at",
                "extracted",
                "message_results",
            ):
                session.pop(completion_key, None)
            last_question = ""
            for m in reversed(msgs):
                if m["role"] == "assistant":
                    last_question = m["content"]
                    break

            display = last_question
            highlight = None
            hl_match = _re.search(r'\{"highlight_section":\s*"([^"]+)"\}', display)
            if hl_match:
                highlight = hl_match.group(1)
                display = display.replace(hl_match.group(0), "").strip()

            result: dict[str, Any] = {
                "session_id": session_id,
                "message": display,
                "turn": session["turn_count"],
                "phase": _discovery_phase(session["turn_count"]),
                "min_turns": MIN_TURNS,
                "max_turns": _planned_questions(session),
                "planned_questions": _planned_questions(session),
                "extraction_ready": False,
                "can_complete": session["turn_count"] >= MIN_TURNS,
                "status": "active",
                "redo": True,
            }
            if highlight:
                result["highlight_section"] = highlight
            if request_id:
                redo_results = session.setdefault("redo_results", {})
                redo_results[request_id] = result
                while len(redo_results) > 32:
                    redo_results.pop(next(iter(redo_results)))
                session.setdefault("redo_source_interactions", {})[
                    request_id
                ] = removed_source_interaction_id
            await _delete_discovery_answer(
                session["person_id"],
                session_id,
                removed_turn_index,
            )
            try:
                await _set_session(session_id, session)
            except Exception:
                if request_id:
                    try:
                        committed_session = await _get_session(session_id)
                        committed = (
                            committed_session.get("redo_results", {}).get(request_id)
                            if committed_session
                            else None
                        )
                    except Exception:
                        committed = None
                    if isinstance(committed, dict):
                        await _record_discovery_answer_retracted(
                            session["person_id"],
                            session_id,
                            removed_turn_index,
                            source_interaction_id=removed_source_interaction_id,
                        )
                        return committed
                if removed_answer:
                    try:
                        await _persist_discovery_answer(
                            session["person_id"],
                            session_id,
                            removed_turn_index,
                            removed_answer,
                        )
                    except Exception:
                        pass
                raise
            await _record_discovery_answer_retracted(
                session["person_id"],
                session_id,
                removed_turn_index,
                source_interaction_id=removed_source_interaction_id,
            )
            return result
