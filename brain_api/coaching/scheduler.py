from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from settings import settings

from ..llm_client import get_llm_client
from ..privacy_erasure import person_write_allowed
from .db import connect
from .followup import FREQUENCY_OPTIONS
from .memory import recall_context
from .messaging.registry import get_messaging_provider
from .whatsapp_reminders import run_whatsapp_reminders

_client = get_llm_client()
_scheduler: Any | None = None

CHECKIN_SYSTEM = """You are Starity, a career accountability coach sending a focused check-in.

Use only the supplied saved plan and person context. Never invent an action,
deadline, status, employer, goal, metric, or personal detail. If there is no
pending saved action, generation must stop before you are called.

You have the person's active plan with specific action items and due dates. Your job:
1. Identify the action item that's most urgent (due soonest, still pending or in_progress).
2. Break that action into 1-2 MICRO-TASKS they can do TODAY in under 30 minutes each.
3. Reference the specific action item, its due date, and why it matters.
4. Be direct and specific — not vague encouragement.

BAD check-in: "Hey! How's your career plan going? Keep it up! 🌟"
GOOD check-in: "Your system design practice is due July 20th and you haven't started yet. Here's your micro-task for today: spend 25 minutes reading Chapter 5 of DDIA (the replication chapter) and draw one diagram of leader-follower replication. That's it — just one diagram. Send me a photo when done."

Keep it to 2-4 sentences. No emoji. No markdown. Sound like a direct, caring human coach — not a notification bot."""


class CheckinGenerationUnavailable(RuntimeError):
    """Raised when a grounded accountability check-in cannot be generated."""


async def _generate_checkin(person_id: str) -> str:
    try:
        context = await recall_context(person_id)

        # Get active plans for plan-aware check-ins.
        from .plans import get_all_plans

        plans = await get_all_plans(person_id, status="active")
        plan_context = ""
        if plans:
            for plan in plans[:2]:
                action_points = plan.get("action_points", [])
                pending = [
                    action
                    for action in action_points
                    if action.get("status") in ("pending", "in_progress")
                ]
                if pending:
                    plan_context += (
                        f"\nPlan: {plan.get('title', 'Untitled plan')}"
                        "\nUpcoming actions:\n"
                    )
                    for action in pending[:3]:
                        plan_context += (
                            f"- {action.get('title', '')} "
                            f"(due {action.get('due_date') or 'not set'}, "
                            f"status: {action.get('status', 'pending')})\n"
                        )
                        if action.get("how"):
                            plan_context += f"  How: {action['how']}\n"

        if not plan_context.strip():
            raise CheckinGenerationUnavailable(
                "no pending saved action is available for a grounded check-in"
            )

        user = (
            f"Person context:\n{context}\n\n"
            "Active plans and upcoming actions:\n"
            f"{plan_context or 'No active plan data is available.'}\n\n"
            f"Today's date: {datetime.now(timezone.utc).strftime('%Y-%m-%d')}\n\n"
            "Write the accountability check-in message now. Focus on the most "
            "urgent pending action."
        )
        resp = await _client.messages.create(
            model=settings.model_for("reasoning"),
            max_tokens=300,
            system=CHECKIN_SYSTEM,
            messages=[{"role": "user", "content": user}],
            task="reasoning",
            person_id=person_id,
            request_type="mentor_session",
        )
        body = resp.content[0].text.strip()
        if not body:
            raise ValueError("check-in model returned an empty response")
        return body
    except CheckinGenerationUnavailable:
        raise
    except Exception as exc:
        raise CheckinGenerationUnavailable(
            "grounded check-in generation unavailable"
        ) from exc


async def run_due_followups() -> dict:
    """
    Persist each due check-in before dispatching it.

    The stable delivery key and committed ``dispatching`` claim make retries
    at-most-once: an interrupted provider call is left for reconciliation and
    is never blindly sent again by the interval scheduler.
    """
    try:
        conn = await connect()
    except Exception:  # noqa: BLE001 - asyncpg exposes several connection failures
        return {"processed": 0, "reason": "store unavailable"}
    processed, sent, queued, failed = 0, 0, 0, 0
    try:
        candidates = await conn.fetch(
            """
            SELECT person_id
            FROM followup_preferences
            WHERE consent = TRUE
              AND next_due_at IS NOT NULL
              AND next_due_at <= now()
            ORDER BY next_due_at
            LIMIT 100
            """,
        )
        provider = get_messaging_provider()
        for candidate in candidates:
            pid = str(candidate["person_id"])
            try:
                body = await _generate_checkin(pid)
            except CheckinGenerationUnavailable:
                failed += 1
                continue
            dispatch = None
            async with conn.transaction():
                if not await person_write_allowed(conn, pid):
                    continue
                row = await conn.fetchrow(
                    """
                    SELECT person_id, channel, frequency, whatsapp_number,
                           next_due_at
                    FROM followup_preferences
                    WHERE person_id = $1
                      AND consent = TRUE
                      AND next_due_at IS NOT NULL
                      AND next_due_at <= now()
                    FOR UPDATE
                    """,
                    pid,
                )
                if not row:
                    continue
                due_at = row["next_due_at"]
                delivery_key = f"{pid}:{due_at.isoformat()}"
                is_whatsapp = bool(
                    row["channel"] == "whatsapp" and row["whatsapp_number"]
                )
                status = "dispatching" if is_whatsapp else "pending"
                outbox = await conn.fetchrow(
                    """
                    INSERT INTO followup_outbox (
                        person_id, channel, body, status, scheduled_for,
                        delivery_key, claimed_at
                    )
                    VALUES ($1,$2,$3,$4,$5,$6,now())
                    ON CONFLICT (delivery_key) DO NOTHING
                    RETURNING id
                    """,
                    pid,
                    row["channel"],
                    body,
                    status,
                    due_at,
                    delivery_key,
                )
                if not outbox:
                    continue
                await conn.execute(
                    """
                    UPDATE followup_preferences
                    SET next_due_at = now() + $2, updated_at = now()
                    WHERE person_id = $1
                    """,
                    row["person_id"],
                    FREQUENCY_OPTIONS.get(
                        row["frequency"],
                        FREQUENCY_OPTIONS["weekly"],
                    ),
                )
                processed += 1
                if is_whatsapp:
                    dispatch = {
                        "id": str(outbox["id"]),
                        "person_id": pid,
                        "to": str(row["whatsapp_number"]),
                        "body": body,
                    }
                else:
                    queued += 1

            if dispatch is None:
                continue

            # The outbox claim above is committed before the provider is called.
            # Keep the erasure lock through dispatch so account deletion cannot
            # interleave between the final tombstone check and the external send.
            async with conn.transaction():
                if not await person_write_allowed(conn, dispatch["person_id"]):
                    await conn.execute(
                        """
                        UPDATE followup_outbox
                        SET status='cancelled', error='account erased'
                        WHERE id=$1::uuid AND status='dispatching'
                        """,
                        dispatch["id"],
                    )
                    continue
                claimed_status = await conn.fetchval(
                    """
                    SELECT status FROM followup_outbox
                    WHERE id=$1::uuid
                    FOR UPDATE
                    """,
                    dispatch["id"],
                )
                if claimed_status != "dispatching":
                    continue
                result = await provider.send(
                    to=dispatch["to"],
                    body=dispatch["body"],
                )
                status = "sent" if result.ok else "failed"
                err = None if result.ok else result.detail
                await conn.execute(
                    """
                    UPDATE followup_outbox
                    SET status=$2, sent_at=$3, error=$4
                    WHERE id=$1::uuid AND status='dispatching'
                    """,
                    dispatch["id"],
                    status,
                    datetime.now(timezone.utc) if result.ok else None,
                    err,
                )
                sent += 1 if result.ok else 0
                failed += 0 if result.ok else 1
        return {
            "processed": processed,
            "sent": sent,
            "queued": queued,
            "failed": failed,
        }
    finally:
        await conn.close()


def _bounded_interval(name: str, *, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError:
        value = default
    return min(maximum, max(minimum, value))


def start_scheduler() -> None:
    """Start one in-process scheduler for generic and template follow-ups."""
    global _scheduler
    generic_enabled = (
        os.environ.get("FOLLOWUP_SCHEDULER_ENABLED", "false").strip().lower() == "true"
    )
    template_enabled = (
        os.environ.get("WHATSAPP_REMINDER_SCHEDULER_ENABLED", "false").strip().lower()
        == "true"
    )
    if not generic_enabled and not template_enabled:
        return
    if _scheduler is not None and getattr(_scheduler, "running", False):
        return
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    generic_interval = _bounded_interval(
        "FOLLOWUP_SCHEDULER_INTERVAL_MIN",
        default=15,
        minimum=1,
        maximum=1440,
    )
    template_interval = _bounded_interval(
        "WHATSAPP_REMINDER_INTERVAL_MIN",
        default=60,
        minimum=60,
        maximum=1440,
    )
    scheduler = AsyncIOScheduler(timezone=timezone.utc)
    if generic_enabled:
        scheduler.add_job(
            run_due_followups,
            "interval",
            minutes=generic_interval,
            id="followups",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    if template_enabled:
        scheduler.add_job(
            run_whatsapp_reminders,
            "interval",
            minutes=template_interval,
            id="whatsapp-template-reminders",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    scheduler.start()
    _scheduler = scheduler
