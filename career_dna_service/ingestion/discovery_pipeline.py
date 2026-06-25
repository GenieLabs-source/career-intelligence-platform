from __future__ import annotations

"""
Pipeline 2 — Discovery Chat
AI-driven conversation that enriches Career DNA beyond what the resume contains.
Surfaces: goals, motivators, risk tolerance, work style, constraints, hidden strengths.

Flow:
  1. POST /career-dna/discovery/start  → creates session, returns first question
  2. POST /career-dna/discovery/message → user answers, Brain extracts + asks next
  3. POST /career-dna/discovery/complete → closes session, writes all to Neo4j + Postgres
"""

import json
import os
import uuid
from typing import Any

from anthropic import AsyncAnthropic

from ..graph.neo4j_client import run_write

_client = AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

# ── Conversation config ───────────────────────────────────────────────────────

MAX_TURNS = 12  # max questions per session
MIN_TURNS = 5   # minimum before allow complete

DISCOVERY_SYSTEM = """You are the Job Genie Career Discovery Coach — warm, perceptive, and direct.
Your job is to have a natural conversation that surfaces what a résumé cannot show:
career goals, risk tolerance, motivation drivers, work-life preferences, hidden strengths,
real reasons for past role changes, and what the person truly wants next.

Rules:
- Ask ONE question at a time. Never multiple questions in one message.
- Questions should feel like a great mentor asking — not a form.
- After each answer, acknowledge it briefly (1 sentence), then ask the next question.
- Adapt based on what they say. If they reveal something interesting, dig deeper.
- After 5+ exchanges, you may summarise what you've learned and ask if it resonates.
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


# ── Session state (in-memory for now, Redis-backed in production) ─────────────

_sessions: dict[str, dict] = {}


def _get_session(session_id: str) -> dict | None:
    return _sessions.get(session_id)


def _set_session(session_id: str, data: dict) -> None:
    _sessions[session_id] = data


# ── Public API ────────────────────────────────────────────────────────────────

async def start_discovery(person_id: str, career_dna_summary: str = "") -> dict[str, Any]:
    """Start a new discovery session. Returns session_id + first question."""
    session_id = str(uuid.uuid4())

    context = ""
    if career_dna_summary:
        context = f"\n\nI already have their résumé on file. Here is a summary:\n{career_dna_summary}\nBuild on this — don't ask what's already clear from the résumé."

    system = DISCOVERY_SYSTEM + context

    response = await _client.messages.create(
        model="claude-opus-4-8",
        max_tokens=512,
        system=system,
        messages=[
            {
                "role": "user",
                "content": "Hi, I'm ready to start my career discovery session.",
            }
        ],
    )

    first_message = response.content[0].text.strip()

    _set_session(session_id, {
        "person_id": person_id,
        "system": system,
        "messages": [
            {"role": "user", "content": "Hi, I'm ready to start my career discovery session."},
            {"role": "assistant", "content": first_message},
        ],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
    })

    return {
        "session_id": session_id,
        "person_id": person_id,
        "message": first_message,
        "turn": 1,
        "max_turns": MAX_TURNS,
        "status": "active",
    }


async def send_message(session_id: str, user_message: str) -> dict[str, Any]:
    """Process user's answer, return Brain's next question or signal ready-to-complete."""
    session = _get_session(session_id)
    if not session:
        raise ValueError(f"Session {session_id} not found or expired")
    if session["status"] != "active":
        raise ValueError(f"Session {session_id} is {session['status']}")

    session["messages"].append({"role": "user", "content": user_message})

    response = await _client.messages.create(
        model="claude-opus-4-8",
        max_tokens=512,
        system=session["system"],
        messages=session["messages"],
    )

    assistant_message = response.content[0].text.strip()
    session["turn_count"] += 1

    # Check if Brain signalled extraction ready
    extraction_ready = False
    display_message = assistant_message

    if '{"extraction_ready": true}' in assistant_message:
        extraction_ready = True
        display_message = assistant_message.replace('{"extraction_ready": true}', "").strip()
        session["extraction_ready"] = True

    # Auto-complete at max turns
    if session["turn_count"] >= MAX_TURNS:
        extraction_ready = True
        session["extraction_ready"] = True

    session["messages"].append({"role": "assistant", "content": assistant_message})
    _set_session(session_id, session)

    can_complete = session["turn_count"] >= MIN_TURNS

    return {
        "session_id": session_id,
        "message": display_message,
        "turn": session["turn_count"],
        "max_turns": MAX_TURNS,
        "extraction_ready": extraction_ready,
        "can_complete": can_complete,
        "status": "ready_to_complete" if extraction_ready else "active",
    }


async def complete_discovery(session_id: str) -> dict[str, Any]:
    """Extract structured data from conversation and write to Career DNA graph."""
    session = _get_session(session_id)
    if not session:
        raise ValueError(f"Session {session_id} not found")
    if session["turn_count"] < MIN_TURNS:
        raise ValueError(f"Too few turns ({session['turn_count']}). Minimum is {MIN_TURNS}.")

    person_id = session["person_id"]

    # Build conversation transcript for extraction
    transcript = "\n".join(
        f"{m['role'].upper()}: {m['content']}"
        for m in session["messages"]
        if m["role"] in ("user", "assistant")
    )

    # Extract structured intelligence from conversation
    extraction_response = await _client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=2048,
        system=EXTRACTION_SYSTEM,
        messages=[{"role": "user", "content": f"Discovery conversation:\n\n{transcript}"}],
    )

    raw = extraction_response.content[0].text.strip()

    # Strip markdown fences if present
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.rsplit("```", 1)[0].strip()

    try:
        extracted = json.loads(raw)
    except json.JSONDecodeError:
        return {
            "status": "error",
            "reason": "extraction_parse_failed",
            "session_id": session_id,
            "raw": raw[:300],
        }

    # Write to Neo4j Career DNA graph
    await _write_discovery_to_graph(person_id, extracted, session_id)

    # Mark session complete
    session["status"] = "completed"
    session["extracted"] = extracted
    _set_session(session_id, session)

    return {
        "status": "completed",
        "session_id": session_id,
        "person_id": person_id,
        "turns_completed": session["turn_count"],
        "extracted": extracted,
        "confidence": extracted.get("confidence", 0.0),
    }


async def get_session_status(session_id: str) -> dict[str, Any]:
    """Return current session state without advancing it."""
    session = _get_session(session_id)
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

async def _write_discovery_to_graph(person_id: str, data: dict, session_id: str) -> None:
    """Write all extracted discovery data to Career DNA graph."""

    goals = data.get("goals", {})
    motivators = data.get("motivators", {})
    work_style = data.get("work_style", {})
    constraints = data.get("constraints", {})
    confidence = data.get("confidence", 0.7)

    # 1. Goals node
    if goals.get("target_role"):
        await run_write(
            """
            MERGE (p:Person {id: $person_id})
            MERGE (g:Goal {person_id: $person_id})
            SET g.target_role           = $target_role,
                g.target_timeline_months= $timeline,
                g.target_industries     = $industries,
                g.target_locations      = $locations,
                g.salary_floor_inr      = $salary_inr,
                g.salary_floor_usd      = $salary_usd,
                g.source                = 'discovery_chat',
                g.session_id            = $session_id,
                g.confidence            = $confidence,
                g.updated_at            = datetime(),
                g.schema_version        = 1
            MERGE (p)-[:HAS_GOAL]->(g)
            """,
            {
                "person_id": person_id,
                "target_role": goals.get("target_role", ""),
                "timeline": goals.get("target_timeline_months"),
                "industries": goals.get("target_industries", []),
                "locations": goals.get("target_locations", []),
                "salary_inr": goals.get("salary_floor_inr"),
                "salary_usd": goals.get("salary_floor_usd"),
                "session_id": session_id,
                "confidence": confidence,
            },
        )

    # 2. Motivators node
    await run_write(
        """
        MERGE (p:Person {id: $person_id})
        MERGE (m:Motivator {person_id: $person_id})
        SET m.primary_drivers       = $primary,
            m.drains                = $drains,
            m.mission_driven        = $mission_driven,
            m.growth_vs_stability   = $growth_vs_stability,
            m.source                = 'discovery_chat',
            m.session_id            = $session_id,
            m.confidence            = $confidence,
            m.updated_at            = datetime(),
            m.schema_version        = 1
        MERGE (p)-[:HAS_MOTIVATOR]->(m)
        """,
        {
            "person_id": person_id,
            "primary": motivators.get("primary", []),
            "drains": motivators.get("drains", []),
            "mission_driven": motivators.get("mission_driven", False),
            "growth_vs_stability": motivators.get("growth_vs_stability", "balanced"),
            "session_id": session_id,
            "confidence": confidence,
        },
    )

    # 3. Work style node
    await run_write(
        """
        MERGE (p:Person {id: $person_id})
        MERGE (ws:WorkStyle {person_id: $person_id})
        SET ws.collaboration        = $collaboration,
            ws.structure            = $structure,
            ws.pace                 = $pace,
            ws.leadership_appetite  = $leadership,
            ws.remote_preference    = $remote,
            ws.risk_tolerance       = $risk,
            ws.source               = 'discovery_chat',
            ws.session_id           = $session_id,
            ws.confidence           = $confidence,
            ws.updated_at           = datetime(),
            ws.schema_version       = 1
        MERGE (p)-[:HAS_WORK_STYLE]->(ws)
        """,
        {
            "person_id": person_id,
            "collaboration": work_style.get("collaboration", "mixed"),
            "structure": work_style.get("structure", "mixed"),
            "pace": work_style.get("pace", "flexible"),
            "leadership": work_style.get("leadership_appetite", "flexible"),
            "remote": work_style.get("remote_preference", "flexible"),
            "risk": data.get("risk_tolerance", "medium"),
            "session_id": session_id,
            "confidence": confidence,
        },
    )

    # 4. Constraints node
    await run_write(
        """
        MERGE (p:Person {id: $person_id})
        MERGE (c:Constraint {person_id: $person_id})
        SET c.location_locked       = $location_locked,
            c.locations             = $locations,
            c.open_to_relocation    = $relocation,
            c.notice_period_days    = $notice,
            c.industry_exclusions   = $exclusions,
            c.source                = 'discovery_chat',
            c.session_id            = $session_id,
            c.confidence            = $confidence,
            c.updated_at            = datetime(),
            c.schema_version        = 1
        MERGE (p)-[:HAS_CONSTRAINT]->(c)
        """,
        {
            "person_id": person_id,
            "location_locked": constraints.get("location_locked", False),
            "locations": constraints.get("locations", []),
            "relocation": constraints.get("open_to_relocation", True),
            "notice": constraints.get("notice_period_days"),
            "exclusions": constraints.get("industry_exclusions", []),
            "session_id": session_id,
            "confidence": confidence,
        },
    )

    # 5. Hidden strengths as individual nodes
    for strength in data.get("hidden_strengths", []):
        await run_write(
            """
            MERGE (p:Person {id: $person_id})
            MERGE (hs:HiddenStrength {person_id: $person_id, description: $description})
            SET hs.source        = 'discovery_chat',
                hs.session_id   = $session_id,
                hs.confidence   = $confidence,
                hs.updated_at   = datetime(),
                hs.schema_version = 1
            MERGE (p)-[:HAS_HIDDEN_STRENGTH]->(hs)
            """,
            {
                "person_id": person_id,
                "description": strength,
                "session_id": session_id,
                "confidence": confidence,
            },
        )

    # 6. Defining story
    if data.get("defining_story"):
        await run_write(
            """
            MERGE (p:Person {id: $person_id})
            MERGE (ds:DefiningStory {person_id: $person_id})
            SET ds.story        = $story,
                ds.source       = 'discovery_chat',
                ds.session_id   = $session_id,
                ds.confidence   = $confidence,
                ds.updated_at   = datetime(),
                ds.schema_version = 1
            MERGE (p)-[:HAS_DEFINING_STORY]->(ds)
            """,
            {
                "person_id": person_id,
                "story": data["defining_story"],
                "session_id": session_id,
                "confidence": confidence,
            },
        )
