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
import os
import re as _re
import math
import uuid
from typing import Any

import redis.asyncio as aioredis

from ai_gateway import ProviderResponseError, extract_json, gateway
from memory import semantic as semantic_memory

from ..graph.neo4j_client import run_query, run_write_batch

# ── Conversation config ───────────────────────────────────────────────────────

MAX_TURNS = 12  # max questions per session
# Opening + two warm-up questions + four deeper questions must be answered
# before the provider may end the conversation.  ``turn_count`` includes the
# opening assistant question, so eight turns represents seven user answers.
MIN_TURNS = 8

_EXTRACTION_READY_MARKER = '{"extraction_ready": true}'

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
Your job is to have a natural conversation that surfaces what a résumé cannot show:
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
2. Target — what they want next and why
3. Motivators — what energises them at work
4. Risk tolerance — stability vs opportunity trade-off
5. Work style — solo vs team, structured vs ambiguous, pace preference
6. Constraints — location, family, salary floor, industry preferences
7. Hidden strengths — what they're known for that doesn't show on their résumé
8. Defining moment — one experience that shaped how they work"""

EXTRACTION_SYSTEM = """Extract structured career intelligence from this discovery conversation.
Return valid JSON only, no markdown fences.

Schema:
{
  "goals": {
    "target_role": "string",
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
  "hidden_strengths": ["string — things not on résumé"],
  "defining_story": "string — one key experience that shaped how they work",
  "confidence": 0.0-1.0
}"""


def _discovery_phase(turn: int) -> str:
    if turn <= 1:
        return "opening"
    if turn <= 3:
        return "warm_up"
    return "deep_dive"


def _turn_instruction(turn: int) -> str:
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

    readiness = (
        "You may append the exact extraction-ready marker only if the four "
        "deeper questions already answered give enough evidence for a rich profile."
        if turn >= MIN_TURNS
        else "Do not emit JSON or the extraction-ready marker yet."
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
- {thread_instruction}
- {readiness}"""


def _system_for_turn(base_system: str, turn: int) -> str:
    return base_system + _turn_instruction(turn)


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
    if turn == 4:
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
    return f"Building on {grounding},{acknowledgement} {question.capitalize()}"


def _message_matches_stage(
    message: str,
    *,
    phase: str,
    canonical_summary: str,
    onboarding_answers: dict[str, Any],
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

    anchors = _context_anchors(canonical_summary, onboarding_answers)
    return not anchors or any(anchor in lowered for anchor in anchors)


def _validated_stage_message(
    message: str,
    *,
    turn: int,
    canonical_summary: str,
    onboarding_answers: dict[str, Any],
    user_message: str = "",
) -> str:
    phase = _discovery_phase(turn)
    if _message_matches_stage(
        message,
        phase=phase,
        canonical_summary=canonical_summary,
        onboarding_answers=onboarding_answers,
    ):
        return message
    return _stage_fallback_message(
        phase=phase,
        turn=turn,
        canonical_summary=canonical_summary,
        onboarding_answers=onboarding_answers,
        user_message=user_message,
    )


# ── Durable session state ────────────────────────────────────────────────────

_sessions: dict[str, dict] = {}
_session_locks: dict[str, asyncio.Lock] = {}
_message_tasks: dict[tuple[str, str], asyncio.Task] = {}
_completion_tasks: dict[str, asyncio.Task] = {}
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
    redis_client = _get_redis()
    if redis_client is not None:
        person_id = str(data.get("person_id") or "").strip()
        if not person_id:
            raise DiscoverySessionStoreUnavailable(
                "discovery session has no owner"
            )
        try:
            async with redis_client.pipeline(transaction=True) as pipeline:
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

async def start_discovery(
    person_id: str,
    career_dna_summary: str = "",
    onboarding_answers: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Start a new discovery session. Returns session_id + first question."""
    cached = await _get_start_result(person_id, request_id)
    if cached is not None:
        return cached
    session_id = str(uuid.uuid4())
    onboarding_answers = dict(onboarding_answers or {})
    canonical_summary = await _load_canonical_summary(person_id)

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
    system = DISCOVERY_SYSTEM + context

    async with semantic_memory.person_ingestion_guard(person_id):
        cached = await _get_start_result(person_id, request_id)
        if cached is not None:
            return cached
        if onboarding_answers:
            await _persist_onboarding_evidence(person_id, onboarding_answers)
        response = await gateway.generate(
            task="discovery",
            max_tokens=512,
            system=_system_for_turn(system, 1),
            user="Hi, I'm ready to start my career discovery session.",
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
            "max_turns": MAX_TURNS,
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
            "system": system,
            "career_dna_summary": canonical_summary,
            "onboarding_answers": onboarding_answers,
            "messages": [
                {"role": "user", "content": "Hi, I'm ready to start my career discovery session."},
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

        async with semantic_memory.person_ingestion_guard(session["person_id"]):
            # Another worker may have advanced the session while this worker
            # waited on the durable person lock. Always reload shared state.
            session = await _get_session(session_id)
            if not session:
                raise ValueError(f"Session {session_id} not found or expired")
            cached = _cached_message_result(session, request_id, user_message)
            if cached is not None:
                await _persist_discovery_answer(
                    session["person_id"],
                    session_id,
                    max(0, int(cached.get("turn") or 1) - 1),
                    user_message,
                )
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
    answer_persisted = False
    try:
        await _persist_discovery_answer(
            person_id,
            session_id,
            turn_index,
            user_message,
        )
        answer_persisted = True
        pending_messages = [
            *session["messages"],
            {"role": "user", "content": user_message},
        ]

        next_turn = session["turn_count"] + 1
        response = await gateway.generate(
            task="discovery",
            max_tokens=512,
            system=_system_for_turn(session["system"], next_turn),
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
            or next_turn >= MAX_TURNS
        )
        if not extraction_ready:
            display_message = _validated_stage_message(
                display_message,
                turn=next_turn,
                canonical_summary=session.get("career_dna_summary", ""),
                onboarding_answers=session.get("onboarding_answers", {}),
                user_message=user_message,
            )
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
            "max_turns": MAX_TURNS,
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
                "result": result,
            }
            while len(cache) > 64:
                cache.pop(next(iter(cache)))
        # Advanced state and replay result are one Redis transaction, so a lost
        # HTTP response can be retried without advancing the interview twice.
        await _set_session(session_id, session)
        return result
    except Exception:
        if answer_persisted and request_id:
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
                return committed
        if answer_persisted:
            try:
                await _delete_discovery_answer(person_id, session_id, turn_index)
            except Exception:
                # Keep the original provider/store exception. The deterministic
                # evidence ID ensures any retry overwrites, rather than duplicates,
                # a compensation that could not reach Neo4j.
                pass
        raise


async def complete_discovery(session_id: str) -> dict[str, Any]:
    """Coalesce concurrent completion retries for a discovery session."""
    task = _completion_tasks.get(session_id)
    if task is None:
        task = asyncio.create_task(_complete_discovery_once(session_id))
        _completion_tasks[session_id] = task
        task.add_done_callback(
            lambda completed, sid=session_id: _discard_completion_task(sid, completed)
        )
    try:
        return await asyncio.shield(task)
    finally:
        if task.done():
            _discard_completion_task(session_id, task)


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
        async with semantic_memory.person_ingestion_guard(person_id):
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


async def _complete_discovery_guarded(
    session_id: str,
    session: dict[str, Any],
    person_id: str,
) -> dict[str, Any]:
    if session.get("completion_extraction") is None:
        transcript = "\n".join(
            f"{m['role'].upper()}: {m['content']}"
            for m in session["messages"]
            if m["role"] in ("user", "assistant")
        )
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
        extraction_response = await gateway.generate(
            task="extraction",
            max_tokens=2048,
            system=EXTRACTION_SYSTEM,
            user=(
                f"Source context:\n\n{source_context_text}\n\n"
                f"Discovery conversation:\n\n{transcript}"
            ),
        )

        raw = extraction_response.text.strip()
        extraction_usage = _response_usage(extraction_response, stage="extraction")
        session.setdefault("ai_usage", []).append(extraction_usage)
        usage_result = _completed_usage(session["ai_usage"], extraction_usage)

        try:
            extracted = extract_json(raw)
            if not isinstance(extracted, dict):
                raise ProviderResponseError(
                    "Discovery extraction must be a JSON object"
                )
        except ProviderResponseError:
            result = _extraction_error_result(
                session_id=session_id,
                raw=raw,
                usage_result=usage_result,
                reason="extraction_parse_failed",
            )
            # Do not make one malformed provider response terminal. Concurrent
            # callers still share the in-flight task, while an explicit later
            # retry gets a fresh extraction attempt.
            session["last_completion_error"] = result
            await _set_session(session_id, session)
            return result

        try:
            extracted = _validate_discovery_extraction(extracted)
        except ProviderResponseError as exc:
            result = _extraction_error_result(
                session_id=session_id,
                raw=raw,
                usage_result=usage_result,
                reason="extraction_validation_failed",
                detail=str(exc),
            )
            session["last_completion_error"] = result
            await _set_session(session_id, session)
            return result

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
    )

    session["status"] = "completed"
    session["extracted"] = extracted
    session.pop("last_completion_error", None)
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
    """Return current session state without advancing it."""
    session = await _get_session(session_id)
    if not session:
        raise ValueError(f"Session {session_id} not found")
    extraction_ready = session.get("extraction_ready", False)
    status = session["status"]
    if status == "active" and extraction_ready:
        status = "ready_to_complete"
    return {
        "session_id": session_id,
        "person_id": session["person_id"],
        "turn_count": session["turn_count"],
        "phase": _discovery_phase(session["turn_count"]),
        "min_turns": MIN_TURNS,
        "max_turns": MAX_TURNS,
        "status": status,
        "extraction_ready": extraction_ready,
        "can_complete": session["turn_count"] >= MIN_TURNS,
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
            keys = [_session_key(session_id) for session_id in session_ids]
            await redis_client.delete(
                *keys,
                *start_keys,
                person_key,
                _person_start_index_key(person_id),
            )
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
        narrative = await get_career_narrative(person_id)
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
) -> None:
    """Persist an exact answer under a deterministic per-turn identity."""
    message = user_message
    evidence_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            (
                f"career-dna:discovery-answer:{person_id}:{session_id}:"
                f"{turn_index}"
            ),
        )
    )
    payload = {
        "session_id": session_id,
        "turn_index": turn_index,
        "message": message,
    }
    data_json = json.dumps(payload, ensure_ascii=True, sort_keys=True)
    await run_write_batch([(
        """
        MERGE (p:Person {id: $person_id})
        MERGE (ae:AdditionalEvidence {id: $evidence_id})
          ON CREATE SET ae.created_at = datetime()
        SET ae.person_id = $person_id,
            ae.category = 'discovery_user_answer',
            ae.reason = 'user_provided_miscellaneous',
            ae.text = $message,
            ae.data_json = $data_json,
            ae.data_hash = $data_hash,
            ae.source = 'discovery_chat',
            ae.session_id = $session_id,
            ae.turn_index = $turn_index,
            ae.schema_version = 1,
            ae.updated_at = datetime()
        MERGE (p)-[has_evidence:HAS_ADDITIONAL_EVIDENCE]->(ae)
        SET has_evidence.source = 'discovery_chat'
        """,
        {
            "person_id": person_id,
            "evidence_id": evidence_id,
            "message": message,
            "data_json": data_json,
            "data_hash": str(uuid.uuid5(uuid.NAMESPACE_URL, data_json)),
            "session_id": session_id,
            "turn_index": turn_index,
        },
    )])


async def _delete_discovery_answer(
    person_id: str,
    session_id: str,
    turn_index: int,
) -> None:
    """Compensate a graph write when provider/shared-session commit fails."""
    evidence_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"career-dna:discovery-answer:{person_id}:{session_id}:{turn_index}",
        )
    )
    await run_write_batch([(
        """
        MATCH (ae:AdditionalEvidence {id: $evidence_id, person_id: $person_id})
        DETACH DELETE ae
        """,
        {"person_id": person_id, "evidence_id": evidence_id},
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
    return {
        "discovery": _summarize_usage(discovery_records),
        "extraction": extraction_usage,
        "total": _summarize_usage(records),
    }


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
}

_DISCOVERY_TOP_LEVEL_FIELDS = {
    *_DISCOVERY_OBJECT_SCHEMAS,
    "risk_tolerance",
    "hidden_strengths",
    "defining_story",
    "confidence",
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
        if key != "confidence"
    )
    if not has_career_data:
        raise ProviderResponseError(
            "Discovery extraction must contain at least one career intelligence field"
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
) -> None:
    """Upsert discovery facts without manufacturing values for unanswered fields."""

    data = _validate_discovery_extraction(data)
    confidence = data.get("confidence")
    graph_statements: list[tuple[str, dict[str, Any] | None]] = []
    goals = data.get("goals") if isinstance(data.get("goals"), dict) else {}
    motivators = data.get("motivators") if isinstance(data.get("motivators"), dict) else {}
    work_style = data.get("work_style") if isinstance(data.get("work_style"), dict) else {}
    constraints = data.get("constraints") if isinstance(data.get("constraints"), dict) else {}

    goal_properties = _mapped_properties(
        goals,
        {
            "target_role": "target_role",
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
            properties=work_style_properties,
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
            properties=constraint_properties,
        )

    for strength in data.get("hidden_strengths") or []:
        if not isinstance(strength, str) or not strength.strip():
            continue
        properties = {
            "person_id": person_id,
            "description": strength,
            **_discovery_metadata(session_id, confidence),
        }
        graph_statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (hs:HiddenStrength {person_id: $person_id, description: $description})
            SET hs = $properties,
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
            **_discovery_metadata(session_id, confidence),
        }
        graph_statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (ds:DefiningStory {person_id: $person_id})
            SET ds += $properties,
                ds.updated_at = datetime()
            MERGE (p)-[:HAS_DEFINING_STORY]->(ds)
            """,
            {"person_id": person_id, "properties": properties},
        ))

    await run_write_batch(graph_statements)


def _mapped_properties(source: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    return {
        destination: source[source_key]
        for source_key, destination in mapping.items()
        if source_key in source and source[source_key] is not None
    }


def _has_information(properties: dict[str, Any]) -> bool:
    return any(value not in (None, "", [], {}) for value in properties.values())


def _discovery_metadata(session_id: str, confidence: Any) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "source": "discovery_chat",
        "session_id": session_id,
        "schema_version": 2,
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
    properties: dict[str, Any],
) -> None:
    node_properties = {
        "person_id": person_id,
        **properties,
        **_discovery_metadata(session_id, confidence),
    }
    graph_statements.append((
        f"""
        MERGE (p:Person {{id: $person_id}})
        MERGE ({variable}:{label} {{person_id: $person_id}})
        SET {variable} += $properties,
            {variable}.updated_at = datetime()
        MERGE (p)-[:{relationship}]->({variable})
        """,
        {"person_id": person_id, "properties": node_properties},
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
        async with semantic_memory.person_ingestion_guard(session["person_id"]):
            session = await _get_session(session_id)
            if not session:
                raise ValueError(f"Session {session_id} not found or expired")
            if request_id:
                cached = session.get("redo_results", {}).get(request_id)
                if isinstance(cached, dict):
                    await _delete_discovery_answer(
                        session["person_id"],
                        session_id,
                        max(0, int(cached.get("turn") or 0)),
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
            if msgs[-1]["role"] == "assistant" and msgs[-2]["role"] == "user":
                removed_answer = str(msgs[-2].get("content") or "")
                msgs = msgs[:-2]
            session["messages"] = msgs
            session["turn_count"] = max(1, session["turn_count"] - 1)
            session["extraction_ready"] = False
            session["status"] = "active"
            # A previous completion attempt may have successfully extracted a
            # payload before the graph write failed. Once the user changes an
            # answer that extraction is stale and must never be reused.
            for completion_key in (
                "completion_extraction",
                "completion_extraction_usage",
                "completion_result",
                "last_completion_error",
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
                "max_turns": MAX_TURNS,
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
            return result
