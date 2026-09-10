from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Literal

from ..privacy_erasure import person_write_allowed
from .db import connect

# Frequency options offered to the user, mapped to an interval. The coach ties the
# suggested frequency to the plan's timeline (short sprint → daily, 30-day → weekly).
FollowupChannel = Literal["webapp", "whatsapp"]
FollowupFrequency = Literal["daily", "every_2_days", "weekly", "biweekly"]
DEFAULT_CHANNEL: FollowupChannel = "webapp"
DEFAULT_FREQUENCY: FollowupFrequency = "weekly"

FREQUENCY_OPTIONS = {
    "daily": timedelta(days=1),
    "every_2_days": timedelta(days=2),
    "weekly": timedelta(days=7),
    "biweekly": timedelta(days=14),
}

VALID_CHANNELS = {"webapp", "whatsapp"}


def whatsapp_welcome_entity_key(phone_number: str) -> str:
    """Return a non-reversible identity for one normalized linked phone."""
    return hashlib.sha256(phone_number.encode()).hexdigest()


def whatsapp_welcome_delivery_key(person_id: str, phone_number: str) -> str:
    """Match the template outbox's stable one-per-person/phone occurrence key."""
    entity_key = whatsapp_welcome_entity_key(phone_number)
    material = f"whatsapp-template-v1|{person_id}|welcome_linked|{entity_key}|once"
    return hashlib.sha256(material.encode()).hexdigest()


class FollowupPersistenceUnavailable(RuntimeError):
    """Raised when saved follow-up preferences cannot be read or written."""


def normalize_whatsapp_number(value: str | None) -> str:
    """Return a minimally validated E.164 number without display separators."""
    if value is None:
        raise ValueError("whatsapp_number is required for WhatsApp follow-ups")
    raw = value.strip()
    removable = {" ", "-", "(", ")", "."}
    digits_characters = set("0123456789")
    if any(
        not (
            character in digits_characters or character == "+" or character in removable
        )
        for character in raw
    ):
        raise ValueError("whatsapp_number must be a valid international number")
    compact = "".join(character for character in raw if character not in removable)
    digits = compact[1:] if compact.startswith("+") else ""
    if (
        not digits.isdigit()
        or not 8 <= len(digits) <= 15
        or digits.startswith("0")
        or compact.count("+") != 1
    ):
        raise ValueError(
            "whatsapp_number must use E.164 format, for example +919876543210"
        )
    return f"+{digits}"


def suggest_frequency(horizon: str | None) -> str:
    """Recommend a cadence based on the plan horizon."""
    h = (horizon or "").lower()
    if "week" in h and "sprint" in h or "1 week" in h or "7 day" in h:
        return "daily"
    if "90" in h or "quarter" in h or "3 month" in h:
        return "biweekly"
    return "weekly"  # default for ~30-day plans


async def set_preference(
    *,
    person_id: str,
    consent: bool,
    channel: FollowupChannel = DEFAULT_CHANNEL,
    frequency: FollowupFrequency = DEFAULT_FREQUENCY,
    whatsapp_number: str | None = None,
) -> dict:
    """Record the user's follow-up consent + channel + cadence. WhatsApp requires consent."""
    if channel not in VALID_CHANNELS:
        raise ValueError(f"channel must be one of {sorted(VALID_CHANNELS)}")
    if frequency not in FREQUENCY_OPTIONS:
        raise ValueError(f"frequency must be one of {list(FREQUENCY_OPTIONS)}")
    if consent and channel == "whatsapp":
        whatsapp_number = normalize_whatsapp_number(whatsapp_number)
    else:
        # A number has no purpose without active WhatsApp consent. Avoid
        # retaining an unrelated number supplied by an old or custom client.
        whatsapp_number = None
    next_due = None
    if consent:
        next_due = datetime.now(timezone.utc) + FREQUENCY_OPTIONS[frequency]

    try:
        conn = await connect()
    except Exception as exc:
        raise FollowupPersistenceUnavailable(
            "follow-up preference store unavailable"
        ) from exc
    try:
        try:
            async with conn.transaction():
                if not await person_write_allowed(conn, person_id):
                    return {"stored": False, "reason": "account erased"}
                previous = await conn.fetchrow(
                    """
                    SELECT consent, channel, whatsapp_number
                    FROM followup_preferences
                    WHERE person_id=$1
                    FOR UPDATE
                    """,
                    person_id,
                )
                linked_transition = bool(
                    consent
                    and channel == "whatsapp"
                    and whatsapp_number
                    and not (
                        previous
                        and previous["consent"] is True
                        and previous["channel"] == "whatsapp"
                        and previous["whatsapp_number"] == whatsapp_number
                    )
                )
                await conn.execute(
                    """
                    INSERT INTO followup_preferences
                      (person_id, consent, channel, frequency, whatsapp_number, next_due_at, updated_at)
                    VALUES ($1,$2,$3,$4,$5,$6, now())
                    ON CONFLICT (person_id) DO UPDATE SET
                      consent=$2, channel=$3, frequency=$4, whatsapp_number=$5,
                      next_due_at=$6, updated_at=now()
                    """,
                    person_id,
                    consent,
                    channel,
                    frequency,
                    whatsapp_number,
                    next_due,
                )
                if linked_transition:
                    entity_key = whatsapp_welcome_entity_key(whatsapp_number)
                    await conn.execute(
                        """
                        INSERT INTO whatsapp_template_outbox (
                            person_id, template_name, language, entity_key,
                            variables, components, delivery_key, scheduled_for
                        ) VALUES (
                            $1, 'welcome_linked', NULL, $2,
                            '{}'::jsonb, NULL, $3, now()
                        )
                        ON CONFLICT (delivery_key) DO NOTHING
                        """,
                        person_id,
                        entity_key,
                        whatsapp_welcome_delivery_key(person_id, whatsapp_number),
                    )
                return {
                    "stored": True,
                    "consent": consent,
                    "channel": channel,
                    "frequency": frequency,
                    "next_due_at": next_due.isoformat() if next_due else None,
                }
        except FollowupPersistenceUnavailable:
            raise
        except Exception as exc:
            raise FollowupPersistenceUnavailable(
                "follow-up preference could not be saved"
            ) from exc
    finally:
        try:
            await conn.close()
        except Exception:  # noqa: BLE001,S110 - cleanup must preserve result
            pass


async def get_preference(person_id: str) -> dict | None:
    try:
        conn = await connect()
    except Exception as exc:
        raise FollowupPersistenceUnavailable(
            "follow-up preference store unavailable"
        ) from exc
    try:
        try:
            row = await conn.fetchrow(
                "SELECT consent, channel, frequency, whatsapp_number, next_due_at "
                "FROM followup_preferences WHERE person_id=$1",
                person_id,
            )
        except Exception as exc:
            raise FollowupPersistenceUnavailable(
                "follow-up preference store unavailable"
            ) from exc
        if not row:
            return None
        return {
            "consent": row["consent"],
            "channel": row["channel"],
            "frequency": row["frequency"],
            "whatsapp_number": row["whatsapp_number"],
            "next_due_at": row["next_due_at"].isoformat()
            if row["next_due_at"]
            else None,
        }
    finally:
        try:
            await conn.close()
        except Exception:  # noqa: BLE001,S110 - cleanup must preserve result
            pass
