from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..privacy_erasure import person_write_allowed
from .db import connect

# Frequency options offered to the user, mapped to an interval. The coach ties the
# suggested frequency to the plan's timeline (short sprint → daily, 30-day → weekly).
FREQUENCY_OPTIONS = {
    "daily":        timedelta(days=1),
    "every_2_days": timedelta(days=2),
    "weekly":       timedelta(days=7),
    "biweekly":     timedelta(days=14),
}

VALID_CHANNELS = {"webapp", "whatsapp"}


def suggest_frequency(horizon: str | None) -> str:
    """Recommend a cadence based on the plan horizon."""
    h = (horizon or "").lower()
    if "week" in h and "sprint" in h or "1 week" in h or "7 day" in h:
        return "daily"
    if "90" in h or "quarter" in h or "3 month" in h:
        return "biweekly"
    return "weekly"  # default for ~30-day plans


async def set_preference(*, person_id: str, consent: bool, channel: str = "webapp",
                         frequency: str = "weekly", whatsapp_number: str | None = None) -> dict:
    """Record the user's follow-up consent + channel + cadence. WhatsApp requires consent."""
    if channel not in VALID_CHANNELS:
        channel = "webapp"
    if frequency not in FREQUENCY_OPTIONS:
        frequency = "weekly"
    next_due = None
    if consent:
        next_due = datetime.now(timezone.utc) + FREQUENCY_OPTIONS[frequency]

    try:
        conn = await connect()
    except Exception:
        return {"stored": False, "reason": "store unavailable"}
    try:
        async with conn.transaction():
            if not await person_write_allowed(conn, person_id):
                return {"stored": False, "reason": "account erased"}
            await conn.execute(
                """
                INSERT INTO followup_preferences
                  (person_id, consent, channel, frequency, whatsapp_number, next_due_at, updated_at)
                VALUES ($1,$2,$3,$4,$5,$6, now())
                ON CONFLICT (person_id) DO UPDATE SET
                  consent=$2, channel=$3, frequency=$4, whatsapp_number=$5,
                  next_due_at=$6, updated_at=now()
                """,
                person_id, consent, channel, frequency, whatsapp_number, next_due,
            )
            return {"stored": True, "consent": consent, "channel": channel,
                    "frequency": frequency,
                    "next_due_at": next_due.isoformat() if next_due else None}
    finally:
        await conn.close()


async def get_preference(person_id: str) -> dict | None:
    try:
        conn = await connect()
    except Exception:
        return None
    try:
        row = await conn.fetchrow(
            "SELECT consent, channel, frequency, whatsapp_number, next_due_at "
            "FROM followup_preferences WHERE person_id=$1",
            person_id,
        )
        if not row:
            return None
        return {
            "consent": row["consent"], "channel": row["channel"],
            "frequency": row["frequency"], "whatsapp_number": row["whatsapp_number"],
            "next_due_at": row["next_due_at"].isoformat() if row["next_due_at"] else None,
        }
    finally:
        await conn.close()
