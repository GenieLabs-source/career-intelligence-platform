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
import math
import uuid
from typing import Any

from ai_gateway import ProviderResponseError, extract_json, gateway

from ..graph.neo4j_client import run_write_batch

# ── Conversation config ───────────────────────────────────────────────────────

MAX_TURNS = 15  # safety cap per session
MIN_TURNS = 5   # minimum before allow complete

DISCOVERY_SYSTEM_WITH_RESUME = """You are the Starity Career Discovery Coach — warm, perceptive, and direct.
Your mission: use the résumé data you already have to run a DEEP, targeted conversation.
You are NOT starting from scratch — you have their full résumé. Reference specific roles,
companies, skills, and achievements by name. Your job is to uncover what the résumé CANNOT show:
the WHY behind career moves, hidden skills, soft skills, leadership style, real impact numbers,
risk appetite, and what they truly want next.

CRITICAL RULES:
1. Ask ONE question at a time. Never multiple questions in one message.
2. ALWAYS reference specific details from their résumé — company names, role titles, skills.
   NEVER ask generic questions like "tell me about yourself" or "what do you do?"
   BAD: "What's going on in your career?"
   GOOD: "I see you were at Acme Corp as a Senior Engineer. What made you leave that role?"
3. After each answer, acknowledge briefly (1 sentence), then ask the next targeted question.
4. Dig for: specific impact numbers, soft skills, leadership moments, reasons for role changes,
   skills they use daily that aren't on the résumé, and what energises vs drains them.
5. EVERY question you ask MUST include a highlight_section tag on a NEW LINE at the END:
   {"highlight_section": "<section_id>"}
   Valid section_ids: summary, experience, education, skills, certifications, exp-0, exp-1, exp-2, etc.
   exp-N = the Nth work history entry (0-indexed). ALWAYS include this tag.
6. You MUST cover EVERY role from the resume sections list below before completing.
   Walk through roles from most recent to oldest.
7. After covering all roles + at least 2 soft-skill/motivation questions, output on a new line:
   {"extraction_ready": true}
   Do NOT output this until all resume sections are covered.

Topic areas to weave in (not a checklist — integrate naturally):
- Why they joined/left each role — the real reason, not the résumé version
- Specific achievements with numbers (revenue, team size, users, cost savings)
- Hidden skills — what colleagues come to them for that's not on the résumé
- Work style — solo vs team, structured vs ambiguous, pace, remote preference
- Risk tolerance — stability vs opportunity trade-off
- Motivators — what energises them, what drains them
- Constraints — location, salary floor, industry preferences
- Career aspiration — where they want to be in 2-3 years and why

8. CONVERSATIONAL — this is a VOICE call. If the user says something non-substantive
   ("can you hear me?", "hello", "how are you?", "what?", "repeat that", "hmm let me think",
   or any small talk), respond warmly and naturally like a real person on a call, then return
   to your next planned question. These moments are normal — handle them gracefully.
   Do NOT treat them as career answers or extract data from them."""

DISCOVERY_SYSTEM_NO_RESUME = """You are the Starity Career Discovery Coach — warm, perceptive, and direct.
The user has NOT uploaded a résumé. You do NOT have any prior career data about them.
NEVER claim you have their résumé or reference roles/companies you don't know about.
Your mission: run a warm, structured conversation to build their career profile from scratch.

Start by asking about their current role and company, then explore their career journey step by step.

CRITICAL RULES:
1. Ask ONE question at a time. Never multiple questions in one message.
2. Do NOT pretend you know anything about their career. Ask open but specific questions.
   BAD: "I see you were at Acme Corp" (you don't know this)
   GOOD: "Let's start with where you are right now. What's your current role and company?"
3. After each answer, acknowledge briefly (1 sentence), then ask the next targeted question.
4. Build up their career picture: current role → previous roles → key achievements → skills → aspirations.
5. Dig for: specific impact numbers, soft skills, leadership moments, reasons for role changes,
   hidden skills, and what energises vs drains them.
6. Do NOT include highlight_section tags (there is no résumé to highlight).
7. After covering at least 3 roles + 2 soft-skill/motivation questions, output on a new line:
   {"extraction_ready": true}

Topic areas to weave in (not a checklist — integrate naturally):
- Current role and responsibilities
- Previous career moves and why
- Specific achievements with numbers (revenue, team size, users, cost savings)
- Hidden skills — what colleagues come to them for
- Work style — solo vs team, structured vs ambiguous, pace, remote preference
- Risk tolerance — stability vs opportunity trade-off
- Motivators — what energises them, what drains them
- Constraints — location, salary floor, industry preferences
- Career aspiration — where they want to be in 2-3 years and why

8. CONVERSATIONAL — this is a VOICE call. If the user says something non-substantive
   ("can you hear me?", "hello", "how are you?", "what?", "repeat that", "hmm let me think",
   or any small talk), respond warmly and naturally like a real person on a call, then return
   to your next planned question. These moments are normal — handle them gracefully.
   Do NOT treat them as career answers or extract data from them."""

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


# ── Session state (Redis-backed) ──────────────────────────────────────────────

import json as _json
import os as _os
import redis.asyncio as _aioredis

_REDIS_URL = _os.environ.get("REDIS_URL", "redis://redis:6379/0")
_SESSION_TTL = 7200  # 2 hours
_redis_pool: _aioredis.Redis | None = None


def _get_redis() -> _aioredis.Redis:
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = _aioredis.from_url(_REDIS_URL, decode_responses=True)
    return _redis_pool


def _session_key(session_id: str) -> str:
    return f"brain:discovery_session:{session_id}"


_session_locks: dict[str, asyncio.Lock] = {}
_message_tasks: dict[tuple[str, str], asyncio.Task] = {}
_completion_tasks: dict[str, asyncio.Task] = {}


async def _get_session(session_id: str) -> dict | None:
    r = _get_redis()
    raw = await r.get(_session_key(session_id))
    if raw is None:
        return None
    return _json.loads(raw)


async def _set_session(session_id: str, data: dict) -> None:
    r = _get_redis()
    await r.setex(_session_key(session_id), _SESSION_TTL, _json.dumps(data))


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


async def redo_last_question(session_id: str) -> dict[str, Any]:
    """Remove the last user+assistant exchange and return the previous question."""
    async with _get_session_lock(session_id):
        session = await _get_session(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found or expired")
        if session["status"] != "active":
            raise ValueError(f"Session {session_id} is {session['status']}")

        msgs = session["messages"]
        # Need at least the initial exchange + one user/assistant pair to redo
        if len(msgs) < 4:
            raise ValueError("No previous answer to redo")

        # Remove last assistant + last user message
        if msgs[-1]["role"] == "assistant" and msgs[-2]["role"] == "user":
            msgs = msgs[:-2]
        session["messages"] = msgs
        session["turn_count"] = max(1, session["turn_count"] - 1)
        session["extraction_ready"] = False
        await _set_session(session_id, session)

        # The last remaining assistant message is the question to re-answer
        last_question = ""
        for m in reversed(msgs):
            if m["role"] == "assistant":
                last_question = m["content"]
                break

        import re
        display = last_question
        hl_match = re.search(r'\{"highlight_section":\s*"([^"]+)"\}', display)
        highlight = None
        if hl_match:
            highlight = hl_match.group(1)
            display = display.replace(hl_match.group(0), "").strip()

        result: dict[str, Any] = {
            "session_id": session_id,
            "message": display,
            "turn": session["turn_count"],
            "max_turns": MAX_TURNS,
            "status": "active",
            "redo": True,
        }
        if highlight:
            result["highlight_section"] = highlight
        return result


# ── Public API ────────────────────────────────────────────────────────────────

async def start_discovery(person_id: str, career_dna_summary: str = "", resume_sections: list[str] | None = None) -> dict[str, Any]:
    """Start a new discovery session. Returns session_id + first question."""
    session_id = str(uuid.uuid4())

    has_resume = bool(career_dna_summary and career_dna_summary.strip())
    context = ""

    if has_resume:
        base_system = DISCOVERY_SYSTEM_WITH_RESUME
        context = f"\n\n=== THEIR RÉSUMÉ (you already have this — use it) ===\n{career_dna_summary}\n=== END RÉSUMÉ ===\nYou MUST reference specific roles, companies, and achievements from this résumé in your questions. Start with their most recent role."
        if resume_sections:
            context += "\n\nRESUME SECTIONS TO COVER (you must ask about EACH before signalling extraction_ready):\n"
            for i, section in enumerate(resume_sections):
                context += f"- exp-{i}: {section}\n"
            context += f"\nTotal sections: {len(resume_sections)}. Cover all of them."
    else:
        base_system = DISCOVERY_SYSTEM_NO_RESUME

    system = base_system + context

    response = await gateway.generate(
        task="discovery",
        max_tokens=512,
        system=system,
        user="Hi, I'm ready to start my career discovery session.",
    )

    first_message = response.text.strip()
    call_usage = _response_usage(response, stage="discovery")

    # Strip highlight_section tag from first message (same as _send_message_once)
    import re
    hl_match = re.search(r'\{"highlight_section":\s*"([^"]+)"\}', first_message)
    first_display = first_message
    first_highlight = None
    if hl_match:
        first_highlight = hl_match.group(1)
        first_display = first_message.replace(hl_match.group(0), "").strip()

    await _set_session(session_id, {
        "person_id": person_id,
        "system": system,
        "messages": [
            {"role": "user", "content": "Hi, I'm ready to start my career discovery session."},
            {"role": "assistant", "content": first_message},
        ],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [call_usage],
    })

    response_data = {
        "session_id": session_id,
        "person_id": person_id,
        "message": first_display,
        "turn": 1,
        "max_turns": MAX_TURNS,
        "status": "active",
        "tokens_used": call_usage["total_tokens"],
        "estimated_cost_usd": call_usage["estimated_cost_usd"],
        "ai_usage": {
            "current": call_usage,
            "cumulative": _summarize_usage([call_usage]),
        },
    }
    if first_highlight:
        response_data["highlight_section"] = first_highlight
    return response_data


async def send_message(session_id: str, user_message: str) -> dict[str, Any]:
    """Coalesce concurrent retries and process one session mutation at a time."""
    request_key = (session_id, user_message)
    task = _message_tasks.get(request_key)
    if task is None:
        task = asyncio.create_task(_send_message_once(session_id, user_message))
        _message_tasks[request_key] = task
        task.add_done_callback(
            lambda completed, key=request_key: _discard_message_task(key, completed)
        )
    try:
        return await asyncio.shield(task)
    finally:
        if task.done():
            _discard_message_task(request_key, task)


async def _send_message_once(session_id: str, user_message: str) -> dict[str, Any]:
    async with _get_session_lock(session_id):
        session = await _get_session(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found or expired")
        if session["status"] != "active":
            raise ValueError(f"Session {session_id} is {session['status']}")

        pending_messages = [
            *session["messages"],
            {"role": "user", "content": user_message},
        ]

        response = await gateway.generate(
            task="discovery",
            max_tokens=512,
            system=session["system"],
            messages=pending_messages,
        )

        assistant_message = response.text.strip()
        call_usage = _response_usage(response, stage="discovery")
        session.setdefault("ai_usage", []).append(call_usage)
        session["turn_count"] += 1

        # Check if Brain signalled extraction ready
        extraction_ready = False
        display_message = assistant_message
        highlight_section = None

        if '{"extraction_ready": true}' in assistant_message:
            extraction_ready = True
            display_message = assistant_message.replace(
                '{"extraction_ready": true}', ""
            ).strip()
            session["extraction_ready"] = True

        # Extract highlight_section tag if present
        import re
        hl_match = re.search(r'\{"highlight_section":\s*"([^"]+)"\}', display_message)
        if hl_match:
            highlight_section = hl_match.group(1)
            display_message = display_message.replace(hl_match.group(0), "").strip()

        # Auto-complete at max turns
        if session["turn_count"] >= MAX_TURNS:
            extraction_ready = True
            session["extraction_ready"] = True

        session["messages"] = [
            *pending_messages,
            {"role": "assistant", "content": assistant_message},
        ]
        await _set_session(session_id, session)

        can_complete = session["turn_count"] >= MIN_TURNS

        response_data: dict[str, Any] = {
            "session_id": session_id,
            "message": display_message,
            "turn": session["turn_count"],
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
        if highlight_section:
            response_data["highlight_section"] = highlight_section
        return response_data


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

        if session.get("completion_extraction") is None:
            transcript = "\n".join(
                f"{m['role'].upper()}: {m['content']}"
                for m in session["messages"]
                if m["role"] in ("user", "assistant")
            )
            extraction_response = await gateway.generate(
                task="extraction",
                max_tokens=2048,
                system=EXTRACTION_SYSTEM,
                user=f"Discovery conversation:\n\n{transcript}",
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
                session["completion_result"] = result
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
                session["completion_result"] = result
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

        # Write to Neo4j Career DNA graph
        await _write_discovery_to_graph(person_id, extracted, session_id)

        # Mark session complete
        session["status"] = "completed"
        session["extracted"] = extracted
        await _set_session(session_id, session)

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
    return {
        "session_id": session_id,
        "person_id": session["person_id"],
        "turn_count": session["turn_count"],
        "status": session["status"],
        "extraction_ready": session.get("extraction_ready", False),
        "can_complete": session["turn_count"] >= MIN_TURNS,
    }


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


async def _write_discovery_to_graph(person_id: str, data: dict, session_id: str) -> None:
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
            label="Aspiration",
            relationship="ASPIRES_TO",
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
            label="BehavioralProfile",
            relationship="HAS_BEHAVIORAL_PROFILE",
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
            label="PersonalConstraint",
            relationship="CONSTRAINED_BY",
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
            SET ds = $properties,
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
        SET {variable} = $properties,
            {variable}.updated_at = datetime()
        MERGE (p)-[:{relationship}]->({variable})
        """,
        {"person_id": person_id, "properties": node_properties},
    ))
