from __future__ import annotations

import json
import os
from datetime import date

from settings import settings

from ..llm_client import get_llm_client
from ..privacy_erasure import person_write_allowed
from .db import connect

_client = get_llm_client()

PLAN_MODEL = os.environ.get("PLAN_MODEL") or settings.model_for("frontier")


class PlanPersistenceUnavailable(RuntimeError):
    """The generated plan could not be durably persisted."""


class ErasedPlanSubject(PlanPersistenceUnavailable):
    """The plan owner has an active privacy-erasure tombstone."""


PLAN_SYSTEM = """You are a career strategist with 20 years of experience turning coaching conversations into battle-tested execution plans.

Your plans are NOT generic to-do lists. Every action point must be SPECIFIC and ACTIONABLE with:
- The exact resource/platform/tool to use (with cost if applicable)
- The specific time commitment per day/week
- The measurable outcome that proves it's done
- Why THIS action matters for THIS person specifically (tied to their Career DNA, gaps, or goals)

BAD action point: "Improve system design skills"
GOOD action point: "Complete chapters 5-9 of Designing Data-Intensive Applications (Martin Kleppmann, free PDF available). Do one Excalidraw diagram per chapter summarizing the key patterns. Time: 45 min/day for 2 weeks. Outcome: portfolio of 5 architecture diagrams demonstrating distributed systems fluency — directly addresses the 45% system design score gap blocking your Staff Engineer path."

BAD action point: "Network with professionals in your target industry"
GOOD action point: "Send 5 personalized LinkedIn connection requests per week to Senior PMs at your target companies (Razorpay, CRED, Zerodha). Use this template: reference a specific blog post or product decision they made + one sentence about your relevant experience. Track responses in a spreadsheet. Expected response rate: 15-25%. Goal: 3 informational calls within 3 weeks."

Output ONLY valid JSON:
{
  "title": "short plan name tied to their specific goal",
  "horizon": "e.g. 30 days | 2 weeks sprint | 90 days",
  "summary": "2-3 sentences — what this plan achieves and why it's the right strategy for this person",
  "action_points": [
    {
      "title": "specific, detailed action with resource/tool/platform named",
      "why": "why this matters for THIS person — reference their Career DNA, scores, gaps, or conversation context",
      "how": "step-by-step: what to do, where, how much time, what it costs",
      "done_when": "measurable outcome that proves completion",
      "due_date": "YYYY-MM-DD",
      "status": "pending"
    }
  ]
}
Rules:
- 4-8 action points, sequenced logically (dependencies first).
- Each action must pass this test: "Could someone execute this without googling anything else?" If not, add more detail.
- Space due dates realistically. Account for the person having a full-time job.
- Include costs where relevant (courses, certifications, tools).
- If the conversation doesn't have enough substance for a deep plan, say so in the summary and create a "discovery plan" that gathers the missing information first."""


async def generate_plan(*, person_id: str, message: str, conversation_history: list,
                        career_dna_summary: str) -> dict:
    """Generate a structured action plan with a timeline from the coaching conversation."""
    today = date.today().isoformat()
    user = (
        f"Today is {today}.\n"
        f"Career DNA:\n{career_dna_summary}\n\n"
        f"Conversation so far:\n{json.dumps(conversation_history, indent=2)}\n\n"
        f"Latest from the user: {message}\n\n"
        f"Produce the action plan now."
    )
    resp = await _client.messages.create(
        model=PLAN_MODEL, max_tokens=3000, system=PLAN_SYSTEM,
        messages=[{"role": "user", "content": user}], task="frontier",
        person_id=person_id, request_type="career_map",
    )
    text = resp.content[0].text
    try:
        start, end = text.find("{"), text.rfind("}")
        plan = json.loads(text[start:end + 1])
    except Exception:
        plan = {"title": "Career plan", "horizon": "30 days", "summary": text[:200],
                "action_points": []}
    return plan


async def save_plan(person_id: str, plan: dict, *, session_id: str | None = None) -> str:
    """Persist a new active plan. Multiple plans can be active simultaneously."""
    try:
        conn = await connect()
    except Exception as exc:
        raise PlanPersistenceUnavailable("plan store is unavailable") from exc
    try:
        try:
            async with conn.transaction():
                if not await person_write_allowed(conn, person_id):
                    raise ErasedPlanSubject("account has been erased")
                row = await conn.fetchrow(
                    """
                    INSERT INTO coaching_plans (person_id, title, horizon, plan, status, session_id)
                    VALUES ($1, $2, $3, $4, 'active', $5) RETURNING id
                    """,
                    person_id, plan.get("title"), plan.get("horizon"), json.dumps(plan),
                    session_id,
                )
                if not row or not row["id"]:
                    raise PlanPersistenceUnavailable(
                        "plan store returned no durable identifier"
                    )
                return str(row["id"])
        except (ErasedPlanSubject, PlanPersistenceUnavailable):
            raise
        except Exception as exc:
            raise PlanPersistenceUnavailable("plan could not be persisted") from exc
    finally:
        await conn.close()


async def get_active_plan(person_id: str) -> dict | None:
    try:
        conn = await connect()
    except Exception:
        return None
    try:
        row = await conn.fetchrow(
            "SELECT id, title, horizon, plan, status, updated_at FROM coaching_plans "
            "WHERE person_id=$1 AND status='active' ORDER BY updated_at DESC LIMIT 1",
            person_id,
        )
        if not row:
            return None
        plan = json.loads(row["plan"]) if isinstance(row["plan"], str) else row["plan"]
        return {"id": str(row["id"]), "status": row["status"],
                "updated_at": row["updated_at"].isoformat(), **plan}
    finally:
        await conn.close()


async def get_plan_owner(plan_id: str) -> str | None:
    try:
        conn = await connect()
    except Exception:
        return None
    try:
        row = await conn.fetchrow(
            "SELECT person_id FROM coaching_plans WHERE id=$1::uuid",
            plan_id,
        )
        return str(row["person_id"]) if row else None
    finally:
        await conn.close()


async def get_all_plans(person_id: str, *, status: str | None = None) -> list[dict]:
    """Return all plans for a person, optionally filtered by status."""
    try:
        conn = await connect()
    except Exception:
        return []
    try:
        if status:
            rows = await conn.fetch(
                "SELECT id, title, horizon, plan, status, updated_at FROM coaching_plans "
                "WHERE person_id=$1 AND status=$2 ORDER BY updated_at DESC",
                person_id, status,
            )
        else:
            rows = await conn.fetch(
                "SELECT id, title, horizon, plan, status, updated_at FROM coaching_plans "
                "WHERE person_id=$1 ORDER BY updated_at DESC LIMIT 50",
                person_id,
            )
        out = []
        for row in rows:
            plan = json.loads(row["plan"]) if isinstance(row["plan"], str) else row["plan"]
            out.append({"id": str(row["id"]), "status": row["status"],
                        "updated_at": row["updated_at"].isoformat(), **plan})
        return out
    finally:
        await conn.close()


async def update_plan_status(plan_id: str, status: str) -> bool:
    try:
        conn = await connect()
    except Exception:
        return False
    try:
        async with conn.transaction():
            person_id = await conn.fetchval(
                "SELECT person_id FROM coaching_plans WHERE id=$1::uuid",
                plan_id,
            )
            if not person_id or not await person_write_allowed(conn, str(person_id)):
                return False
            result = await conn.execute(
                "UPDATE coaching_plans SET status=$1, updated_at=now() WHERE id=$2::uuid",
                status, plan_id,
            )
            return result == "UPDATE 1"
    finally:
        await conn.close()


async def update_action_status(plan_id: str, action_index: int, status: str) -> dict | None:
    """Update a single action point's status within a plan."""
    try:
        conn = await connect()
    except Exception:
        return None
    try:
        async with conn.transaction():
            person_id = await conn.fetchval(
                "SELECT person_id FROM coaching_plans WHERE id=$1::uuid",
                plan_id,
            )
            if not person_id or not await person_write_allowed(conn, str(person_id)):
                return None
            row = await conn.fetchrow(
                "SELECT plan FROM coaching_plans WHERE id=$1::uuid FOR UPDATE",
                plan_id,
            )
            if not row:
                return None
            plan = json.loads(row["plan"]) if isinstance(row["plan"], str) else row["plan"]
            aps = plan.get("action_points", [])
            if 0 <= action_index < len(aps):
                aps[action_index]["status"] = status
                await conn.execute(
                    "UPDATE coaching_plans SET plan=$1, updated_at=now() WHERE id=$2::uuid",
                    json.dumps(plan), plan_id,
                )
            return plan
    finally:
        await conn.close()
