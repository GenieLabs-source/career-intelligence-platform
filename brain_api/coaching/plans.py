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
ACTION_STATUSES = frozenset({"pending", "in_progress", "done", "skipped"})
PLAN_STATUSES = frozenset({"active", "completed", "archived"})


class PlanPersistenceUnavailable(RuntimeError):
    """The generated plan could not be durably persisted."""


class PlanGenerationInvalid(RuntimeError):
    """The model did not return a usable, structured roadmap."""


class PlanRequestConflict(ValueError):
    """A request ID was replayed with different roadmap inputs."""


class ErasedPlanSubject(PlanPersistenceUnavailable):
    """The plan owner has an active privacy-erasure tombstone."""


class PlanActionNotFound(LookupError):
    """The requested action index does not exist on the stored plan."""


PLAN_SYSTEM = """You are a career strategist turning coaching conversations into battle-tested execution plans while applying strict source discipline.

SOURCE DISCIPLINE:
- Treat the supplied Career DNA and conversation as the only facts about this person.
- Never invent or assume an employer, role, skill, score, gap, achievement, metric,
  salary, location, target company, constraint, or preference.
- Distinguish recommendations from known facts. A proposed action is not evidence
  that the person has a particular background or gap.
- Do not state current prices, salary figures, market rates, visa rules, course
  availability, response rates, or other changeable facts unless that exact fact
  appears in the supplied context. Instead, make verification of that fact part
  of the action.
- If the sources are too thin for a personalized plan, create a discovery plan
  whose actions collect the missing information. Do not fill gaps with guesses.

Every action point must be specific and executable, including:
- a concrete task using resources actually named by the person, or a step to
  research and select a suitable resource;
- the time commitment;
- a measurable completion condition; and
- why the action follows from an exact fact in the supplied sources. If no such
  fact exists, say which missing fact the action will establish.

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
- Space due dates realistically using only time constraints stated in the sources.
- Do not assume the person has a full-time job; use only constraints present in
  the source data.
- Include costs only when the supplied sources establish them; otherwise include
  a step to verify cost.
- If the conversation does not have enough substance for a deep plan, say so in
  the summary and create a discovery plan that gathers the missing information."""


def _text(value, *, limit: int) -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    return str(value).strip()[:limit]


def _normalize_plan(plan) -> dict:
    """Keep only the plan fields the product renders and bound model output."""
    source = plan if isinstance(plan, dict) else {}
    raw_actions = source.get("action_points")
    raw_actions = raw_actions if isinstance(raw_actions, list) else []
    actions = []
    for raw in raw_actions[:50]:
        if not isinstance(raw, dict):
            continue
        status = _text(raw.get("status"), limit=32)
        actions.append({
            "title": _text(raw.get("title"), limit=500),
            "why": _text(raw.get("why"), limit=4000),
            "how": _text(raw.get("how"), limit=4000),
            "done_when": _text(raw.get("done_when"), limit=2000),
            "due_date": _text(raw.get("due_date"), limit=32),
            "status": status if status in ACTION_STATUSES else "pending",
        })
    return {
        "title": _text(source.get("title"), limit=500) or "Career plan",
        "horizon": _text(source.get("horizon"), limit=100),
        "summary": _text(source.get("summary"), limit=4000),
        "action_points": actions,
    }


def _validate_generated_plan(plan: dict) -> dict:
    """Reject incomplete model output instead of manufacturing roadmap fields."""
    normalized = _normalize_plan(plan)
    if not _text(plan.get("title"), limit=500):
        raise PlanGenerationInvalid("roadmap response had no title")
    if not _text(plan.get("horizon"), limit=100):
        raise PlanGenerationInvalid("roadmap response had no horizon")
    if not _text(plan.get("summary"), limit=4000):
        raise PlanGenerationInvalid("roadmap response had no summary")
    raw_actions = plan.get("action_points")
    if not isinstance(raw_actions, list) or not raw_actions or len(raw_actions) > 8:
        raise PlanGenerationInvalid(
            "roadmap response must contain between one and eight actions"
        )
    required_action_fields = ("title", "why", "how", "done_when", "due_date")
    for index, action in enumerate(raw_actions):
        if not isinstance(action, dict):
            raise PlanGenerationInvalid(
                f"roadmap action {index + 1} was not an object"
            )
        if any(not _text(action.get(field), limit=4000) for field in required_action_fields):
            raise PlanGenerationInvalid(
                f"roadmap action {index + 1} was incomplete"
            )
        try:
            date.fromisoformat(_text(action.get("due_date"), limit=32))
        except ValueError as exc:
            raise PlanGenerationInvalid(
                f"roadmap action {index + 1} had an invalid due date"
            ) from exc
    return normalized


def _plan_status(value) -> str:
    normalized = _text(value, limit=32)
    return normalized if normalized in PLAN_STATUSES else "active"


async def _close_quietly(conn) -> None:
    """A transport close failure must not turn a committed write into a retry."""
    try:
        await conn.close()
    except Exception:
        # The operation has already committed or produced its result. Reporting
        # failure here would invite a duplicate mutation on client retry.
        pass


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
        if start < 0 or end < start:
            raise ValueError("response did not contain a JSON object")
        plan = json.loads(text[start:end + 1])
        if not isinstance(plan, dict):
            raise ValueError("roadmap response was not an object")
        if not _text(plan.get("title"), limit=500):
            raise ValueError("roadmap response had no title")
        if not isinstance(plan.get("action_points"), list):
            raise ValueError("roadmap response had no action point list")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PlanGenerationInvalid(
            "roadmap model returned an invalid structured response"
        ) from exc
    return _validate_generated_plan(plan)


async def save_plan(
    person_id: str,
    plan: dict,
    *,
    session_id: str | None = None,
    request_id: str | None = None,
    request_hash: str | None = None,
) -> str:
    """Persist a new active plan. Multiple plans can be active simultaneously."""
    plan = _normalize_plan(plan)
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
                    INSERT INTO coaching_plans
                        (person_id, title, horizon, plan, status, session_id,
                         request_id, request_hash)
                    VALUES ($1, $2, $3, $4, 'active', $5, $6, $7)
                    ON CONFLICT (person_id, request_id)
                        WHERE request_id IS NOT NULL
                    DO UPDATE SET request_id=EXCLUDED.request_id
                        WHERE coaching_plans.request_hash=EXCLUDED.request_hash
                    RETURNING id, plan, request_hash
                    """,
                    person_id, plan.get("title"), plan.get("horizon"), json.dumps(plan),
                    session_id, request_id, request_hash,
                )
                if not row and request_id:
                    raise PlanRequestConflict(
                        "request_id was already used for a different roadmap"
                    )
                if not row or not row["id"]:
                    raise PlanPersistenceUnavailable(
                        "plan store returned no durable identifier"
                    )
                stored_plan = row["plan"] if "plan" in row else None
                if stored_plan is not None:
                    if isinstance(stored_plan, str):
                        stored_plan = json.loads(stored_plan)
                    normalized_stored = _normalize_plan(stored_plan)
                    plan.clear()
                    plan.update(normalized_stored)
                return str(row["id"])
        except (ErasedPlanSubject, PlanPersistenceUnavailable, PlanRequestConflict):
            raise
        except Exception as exc:
            raise PlanPersistenceUnavailable("plan could not be persisted") from exc
    finally:
        await _close_quietly(conn)


async def get_plan_for_request(
    person_id: str,
    request_id: str,
    request_hash: str,
) -> tuple[str, dict] | None:
    """Load a durable result when its HTTP response or replay-row commit was lost."""
    try:
        conn = await connect()
    except Exception as exc:
        raise PlanPersistenceUnavailable("plan store is unavailable") from exc
    try:
        try:
            row = await conn.fetchrow(
                """
                SELECT id, plan, request_hash
                FROM coaching_plans
                WHERE person_id=$1 AND request_id=$2
                """,
                person_id,
                request_id,
            )
            if not row:
                return None
            if row["request_hash"] != request_hash:
                raise PlanRequestConflict(
                    "request_id was already used for a different roadmap"
                )
            raw_plan = row["plan"]
            if isinstance(raw_plan, str):
                raw_plan = json.loads(raw_plan)
            return str(row["id"]), _normalize_plan(raw_plan)
        except (PlanPersistenceUnavailable, PlanRequestConflict):
            raise
        except Exception as exc:
            raise PlanPersistenceUnavailable("plan replay could not be loaded") from exc
    finally:
        await _close_quietly(conn)


async def get_active_plan(person_id: str) -> dict | None:
    try:
        conn = await connect()
    except Exception as exc:
        raise PlanPersistenceUnavailable("plan store is unavailable") from exc
    try:
        try:
            row = await conn.fetchrow(
                "SELECT id, title, horizon, plan, status, updated_at FROM coaching_plans "
                "WHERE person_id=$1 AND status='active' ORDER BY updated_at DESC LIMIT 1",
                person_id,
            )
            if not row:
                return None
            raw_plan = json.loads(row["plan"]) if isinstance(row["plan"], str) else row["plan"]
            plan = _normalize_plan(raw_plan)
            return {
                **plan,
                "id": str(row["id"]),
                "status": _plan_status(row["status"]),
                "updated_at": row["updated_at"].isoformat(),
            }
        except PlanPersistenceUnavailable:
            raise
        except Exception as exc:
            raise PlanPersistenceUnavailable("plan could not be loaded") from exc
    finally:
        await _close_quietly(conn)


async def get_plan_owner(plan_id: str) -> str | None:
    try:
        conn = await connect()
    except Exception as exc:
        raise PlanPersistenceUnavailable("plan store is unavailable") from exc
    try:
        try:
            row = await conn.fetchrow(
                "SELECT person_id FROM coaching_plans WHERE id=$1::uuid",
                plan_id,
            )
            return str(row["person_id"]) if row else None
        except Exception as exc:
            raise PlanPersistenceUnavailable("plan owner could not be loaded") from exc
    finally:
        await _close_quietly(conn)


async def get_all_plans(person_id: str, *, status: str | None = None) -> list[dict]:
    """Return all plans for a person, optionally filtered by status."""
    try:
        conn = await connect()
    except Exception as exc:
        raise PlanPersistenceUnavailable("plan store is unavailable") from exc
    try:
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
                raw_plan = json.loads(row["plan"]) if isinstance(row["plan"], str) else row["plan"]
                plan = _normalize_plan(raw_plan)
                out.append({
                    **plan,
                    "id": str(row["id"]),
                    "status": _plan_status(row["status"]),
                    "updated_at": row["updated_at"].isoformat(),
                })
            return out
        except PlanPersistenceUnavailable:
            raise
        except Exception as exc:
            raise PlanPersistenceUnavailable("plans could not be loaded") from exc
    finally:
        await _close_quietly(conn)


async def update_plan_status(plan_id: str, status: str) -> bool:
    if status not in PLAN_STATUSES:
        return False
    try:
        conn = await connect()
    except Exception as exc:
        raise PlanPersistenceUnavailable("plan store is unavailable") from exc
    try:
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
        except PlanPersistenceUnavailable:
            raise
        except Exception as exc:
            raise PlanPersistenceUnavailable("plan status could not be updated") from exc
    finally:
        await _close_quietly(conn)


async def update_action_status(plan_id: str, action_index: int, status: str) -> dict | None:
    """Update a single action point's status within a plan."""
    if status not in ACTION_STATUSES or action_index < 0:
        return None
    try:
        conn = await connect()
    except Exception as exc:
        raise PlanPersistenceUnavailable("plan store is unavailable") from exc
    try:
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
                raw_plan = json.loads(row["plan"]) if isinstance(row["plan"], str) else row["plan"]
                plan = _normalize_plan(raw_plan)
                aps = plan.get("action_points", [])
                if action_index >= len(aps):
                    raise PlanActionNotFound("plan action does not exist")
                aps[action_index]["status"] = status
                result = await conn.execute(
                    "UPDATE coaching_plans SET plan=$1, updated_at=now() WHERE id=$2::uuid",
                    json.dumps(plan), plan_id,
                )
                if result != "UPDATE 1":
                    raise PlanPersistenceUnavailable("plan action was not persisted")
                return plan
        except (PlanActionNotFound, PlanPersistenceUnavailable):
            raise
        except Exception as exc:
            raise PlanPersistenceUnavailable("plan action could not be updated") from exc
    finally:
        await _close_quietly(conn)
