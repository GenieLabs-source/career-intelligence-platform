from __future__ import annotations

import os
from datetime import datetime, timezone

from ..llm_client import get_llm_client
from .db import connect
from .followup import FREQUENCY_OPTIONS
from .memory import recall_context
from .messaging.registry import get_messaging_provider

_client = get_llm_client()

CHECKIN_SYSTEM = """You are Starity, a career accountability coach sending a focused check-in.

You have the person's active plan with specific action items and due dates. Your job:
1. Identify the action item that's most urgent (due soonest, still pending or in_progress).
2. Break that action into 1-2 MICRO-TASKS they can do TODAY in under 30 minutes each.
3. Reference the specific action item, its due date, and why it matters.
4. Be direct and specific — not vague encouragement.

BAD check-in: "Hey! How's your career plan going? Keep it up! 🌟"
GOOD check-in: "Your system design practice is due July 20th and you haven't started yet. Here's your micro-task for today: spend 25 minutes reading Chapter 5 of DDIA (the replication chapter) and draw one diagram of leader-follower replication. That's it — just one diagram. Send me a photo when done."

Keep it to 2-4 sentences. No emoji. No markdown. Sound like a direct, caring human coach — not a notification bot."""


async def _generate_checkin(person_id: str) -> str:
    context = await recall_context(person_id)

    # Get active plans for plan-aware check-ins
    from .plans import get_all_plans
    import json
    plans = await get_all_plans(person_id, status="active")
    plan_context = ""
    if plans:
        for p in plans[:2]:
            aps = p.get("action_points", [])
            pending = [a for a in aps if a.get("status") in ("pending", "in_progress")]
            if pending:
                plan_context += f"\nPlan: {p.get('title', 'Career plan')}\nUpcoming actions:\n"
                for a in pending[:3]:
                    plan_context += f"- {a.get('title', '')} (due {a.get('due_date', '?')}, status: {a.get('status', 'pending')})\n"
                    if a.get("how"):
                        plan_context += f"  How: {a['how']}\n"

    user = (
        f"Person context:\n{context}\n\n"
        f"Active plans and upcoming actions:\n{plan_context or 'No active plans.'}\n\n"
        f"Today's date: {datetime.now(timezone.utc).strftime('%Y-%m-%d')}\n\n"
        f"Write the accountability check-in message now. Focus on the most urgent pending action."
    )
    try:
        resp = await _client.messages.create(
            model="claude-sonnet-4-6", max_tokens=300,
            system=CHECKIN_SYSTEM, messages=[{"role": "user", "content": user}],
        )
        return resp.content[0].text.strip()
    except Exception:
        return "Quick check-in — how's progress on your most recent action item? What's blocking you?"


async def run_due_followups() -> dict:
    """
    Find consented users whose check-in is due, generate a message, deliver it
    (WhatsApp → provider; webapp → outbox for the app to surface), and reschedule.
    Idempotent-ish and best-effort; safe to run on an interval.
    """
    try:
        conn = await connect()
    except Exception:
        return {"processed": 0, "reason": "store unavailable"}
    processed, sent, queued, failed = 0, 0, 0, 0
    try:
        due = await conn.fetch(
            """
            SELECT person_id, channel, frequency, whatsapp_number
            FROM followup_preferences
            WHERE consent = TRUE AND next_due_at IS NOT NULL AND next_due_at <= now()
            """,
        )
        provider = get_messaging_provider()
        for row in due:
            processed += 1
            pid = row["person_id"]
            body = await _generate_checkin(pid)

            if row["channel"] == "whatsapp" and row["whatsapp_number"]:
                result = await provider.send(to=row["whatsapp_number"], body=body)
                status = "sent" if result.ok else "failed"
                err = None if result.ok else result.detail
                sent += 1 if result.ok else 0
                failed += 0 if result.ok else 1
            else:
                # webapp: queue for the app to display next time the user is active.
                status, err = "pending", None
                queued += 1

            await conn.execute(
                "INSERT INTO followup_outbox (person_id, channel, body, status, sent_at, error) "
                "VALUES ($1,$2,$3,$4,$5,$6)",
                pid, row["channel"], body, status,
                datetime.now(timezone.utc) if status == "sent" else None, err,
            )
            # Reschedule the next check-in.
            await conn.execute(
                "UPDATE followup_preferences SET next_due_at = now() + $2, updated_at = now() "
                "WHERE person_id = $1",
                pid, FREQUENCY_OPTIONS.get(row["frequency"], FREQUENCY_OPTIONS["weekly"]),
            )
        return {"processed": processed, "sent": sent, "queued": queued, "failed": failed}
    finally:
        await conn.close()


def start_scheduler() -> None:
    """Optionally run the follow-up loop in-process (guarded by env)."""
    if os.environ.get("FOLLOWUP_SCHEDULER_ENABLED", "false").lower() != "true":
        return
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    scheduler = AsyncIOScheduler()
    interval = int(os.environ.get("FOLLOWUP_SCHEDULER_INTERVAL_MIN", "15"))
    scheduler.add_job(run_due_followups, "interval", minutes=interval, id="followups")
    scheduler.start()
