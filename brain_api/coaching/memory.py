from __future__ import annotations

import logging

import hashlib
import json

from memory import semantic as semantic_memory

from ..career_dna_client import get_narrative
from ..privacy_erasure import person_write_allowed
from .db import connect


class MemoryPersistenceUnavailable(RuntimeError):
    """A required coaching-memory write was not durable."""


class ErasedMemorySubject(MemoryPersistenceUnavailable):
    """The memory owner has an active privacy-erasure tombstone."""


async def _close_quietly(conn) -> None:
    try:
        await conn.close()
    except Exception:
        pass


_CREATE_ERASURE_TOMBSTONES_SQL = """
CREATE TABLE IF NOT EXISTS privacy_erasure_tombstones (
    subject_id_hash TEXT PRIMARY KEY,
    erased_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def _person_erasure_hash(person_id: str) -> str:
    return hashlib.sha256(person_id.encode()).hexdigest()


def _person_erasure_lock_id(person_id: str) -> int:
    digest = hashlib.sha256(f"privacy-erasure:{person_id}".encode()).digest()[:8]
    return int.from_bytes(digest, byteorder="big", signed=True)


async def recall_context(person_id: str, *, max_turns: int = 16) -> str:
    """
    Build a compact "what I already know about this person" string from durable
    memory, so the coach answers with full context on ANY channel (voice, webapp,
    WhatsApp) without the user repeating themselves. Best-effort: returns "" if the
    store is unavailable.
    """
    if not person_id:
        return ""
    try:
        career_dna_narrative = await get_narrative(person_id)
    except Exception as exc:
        # get_narrative() already returns "" for a person with no profile, so
        # reaching here means the Career DNA service was unreachable or errored.
        # Both used to collapse to the same silent "", and the coach then
        # answered generically with nothing to distinguish "no resume yet" from
        # "the resume never reached the model".
        logging.getLogger(__name__).warning(
            "Career DNA narrative unavailable for %s; coaching without grounding: %s",
            person_id,
            exc,
        )
        career_dna_narrative = ""

    try:
        conn = await connect()
    except Exception:
        return (
            f"Their background (Career DNA):\n{career_dna_narrative}"
            if career_dna_narrative
            else ""
        )
    try:
        parts: list[str] = []
        if career_dna_narrative:
            parts.append(f"Their background (Career DNA):\n{career_dna_narrative}")

        # Recent conversation turns (any surface), oldest→newest for readability.
        rows = await conn.fetch(
            """
            SELECT surface, turn_type, content, occurred_at
            FROM episodic_memory
            WHERE person_id = $1 AND turn_type = 'conversation_turn'
            ORDER BY occurred_at DESC
            LIMIT $2
            """,
            person_id, max_turns,
        )
        if rows:
            convo = []
            for r in reversed(rows):
                try:
                    c = json.loads(r["content"]) if isinstance(r["content"], str) else r["content"]
                except Exception:
                    c = {}
                who = c.get("role", "user")
                text = c.get("text") or c.get("message") or ""
                ch = f"[{r['surface']}] " if r["surface"] else ""
                if text:
                    convo.append(f"{ch}{who}: {text}")
            if convo:
                parts.append("Recent conversation across channels:\n" + "\n".join(convo))

        # Active plan.
        plan = await conn.fetchrow(
            """
            SELECT title, horizon, plan FROM coaching_plans
            WHERE person_id = $1 AND status = 'active'
            ORDER BY updated_at DESC LIMIT 1
            """,
            person_id,
        )
        if plan:
            try:
                p = json.loads(plan["plan"]) if isinstance(plan["plan"], str) else plan["plan"]
            except Exception:
                p = {}
            aps = p.get("action_points", []) if isinstance(p, dict) else []
            ap_lines = [
                f"  - {a.get('title','')} (due {a.get('due_date','?')}, {a.get('status','pending')})"
                for a in aps
            ]
            parts.append(
                f"Their active plan — {plan['title'] or 'Career plan'} ({plan['horizon'] or 'ongoing'}):\n"
                + ("\n".join(ap_lines) if ap_lines else "  (no action points yet)")
            )

        # Follow-up preference.
        pref = await conn.fetchrow(
            "SELECT consent, channel, frequency FROM followup_preferences WHERE person_id = $1",
            person_id,
        )
        if pref and pref["consent"]:
            parts.append(
                f"Follow-up: they agreed to {pref['frequency']} check-ins on {pref['channel']}."
            )

        return "\n\n".join(parts)
    finally:
        await conn.close()


async def get_history(person_id: str, *, session_id: str | None = None, limit: int = 200) -> list[dict]:
    """Return conversation transcript (oldest→newest), optionally filtered by session."""
    if not person_id:
        return []
    try:
        conn = await connect()
    except Exception as exc:
        raise MemoryPersistenceUnavailable("conversation history is unavailable") from exc
    try:
        try:
            if session_id:
                rows = await conn.fetch(
                    "SELECT surface, content, occurred_at FROM episodic_memory "
                    "WHERE person_id=$1 AND session_id=$2 AND turn_type='conversation_turn' "
                    "ORDER BY occurred_at ASC LIMIT $3",
                    person_id, session_id, limit,
                )
            else:
                rows = await conn.fetch(
                    "SELECT surface, content, occurred_at FROM episodic_memory "
                    "WHERE person_id=$1 AND turn_type='conversation_turn' "
                    "ORDER BY occurred_at ASC LIMIT $2",
                    person_id, limit,
                )
        except Exception as exc:
            raise MemoryPersistenceUnavailable(
                "conversation history could not be loaded"
            ) from exc
        out = []
        for r in rows:
            try:
                c = json.loads(r["content"]) if isinstance(r["content"], str) else r["content"]
            except Exception:
                c = {}
            out.append({"role": c.get("role", "user"), "text": c.get("text", ""),
                        "surface": r["surface"], "at": r["occurred_at"].isoformat()})
        return out
    finally:
        await _close_quietly(conn)


async def list_sessions(person_id: str, *, limit: int = 50) -> list[dict]:
    """Return distinct chat sessions with the first user message as title."""
    if not person_id:
        return []
    try:
        conn = await connect()
    except Exception as exc:
        raise MemoryPersistenceUnavailable("conversation sessions are unavailable") from exc
    try:
        try:
            rows = await conn.fetch(
                """
                SELECT DISTINCT ON (session_id)
                    session_id, content, occurred_at
                FROM episodic_memory
                WHERE person_id = $1
                  AND turn_type = 'conversation_turn'
                  AND session_id IS NOT NULL
                ORDER BY session_id, occurred_at ASC
                """,
                person_id,
            )
        except Exception as exc:
            raise MemoryPersistenceUnavailable(
                "conversation sessions could not be loaded"
            ) from exc
        sessions = []
        for r in rows:
            try:
                c = json.loads(r["content"]) if isinstance(r["content"], str) else r["content"]
            except Exception:
                c = {}
            text = c.get("text", "") or ""
            title = text[:80] + ("…" if len(text) > 80 else "") if text else "Chat"
            sessions.append({
                "session_id": r["session_id"],
                "title": title,
                "started_at": r["occurred_at"].isoformat(),
            })
        sessions.sort(key=lambda s: s["started_at"], reverse=True)
        return sessions[:limit]
    finally:
        await _close_quietly(conn)


async def write_turn(person_id: str, *, role: str, text: str, surface: str,
                     session_id: str | None = None,
                     idempotency_key: str | None = None,
                     raise_on_error: bool = False) -> None:
    """Record a turn; callers may require durability before acknowledging it."""
    if not person_id or not text:
        return
    try:
        conn = await connect()
    except Exception as exc:
        if raise_on_error:
            raise MemoryPersistenceUnavailable("memory store is unavailable") from exc
        return
    try:
        await conn.execute(_CREATE_ERASURE_TOMBSTONES_SQL)
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1)",
                _person_erasure_lock_id(person_id),
            )
            if not await person_write_allowed(conn, person_id):
                raise ErasedMemorySubject("account has been erased")
            await conn.execute(
                """
                INSERT INTO episodic_memory
                  (person_id, session_id, surface, turn_type, content, occurred_at)
                SELECT $1, $2, $3, 'conversation_turn', $4, now()
                WHERE NOT EXISTS (
                    SELECT 1 FROM privacy_erasure_tombstones
                    WHERE subject_id_hash=$5
                )
                AND (
                    $6::text IS NULL OR NOT EXISTS (
                        SELECT 1 FROM episodic_memory
                        WHERE person_id=$1
                          AND content->>'idempotency_key'=$6
                    )
                )
                """,
                person_id,
                session_id,
                surface,
                json.dumps({
                    "role": role,
                    "text": text,
                    **(
                        {"idempotency_key": idempotency_key}
                        if idempotency_key
                        else {}
                    ),
                }),
                _person_erasure_hash(person_id),
                idempotency_key,
            )
    except ErasedMemorySubject:
        if raise_on_error:
            raise
    except Exception as exc:
        if raise_on_error:
            raise MemoryPersistenceUnavailable("memory turn could not be saved") from exc
    finally:
        try:
            await conn.close()
        except Exception:
            # A close error after the transaction resolved does not change its
            # durable outcome and must not invite a duplicate retry.
            pass


# ── Ported from Updated-Starity-Merged ──

async def set_profile(person_id: str, summary: str) -> bool:
    """Store a text summary into the profiles table identity section (upsert)."""
    if not person_id:
        return False
    # This legacy Postgres projection is still a person-scoped write. Serialize
    # it with the shared erasure barrier so a delayed profile request cannot
    # recreate data after account deletion.
    try:
        async with semantic_memory.person_ingestion_guard(person_id):
            conn = None
            try:
                conn = await connect()
                await conn.execute(
                    """
                    INSERT INTO profiles (person_id, identity)
                    VALUES ($1, jsonb_build_object('summary', $2::text))
                    ON CONFLICT (person_id)
                    DO UPDATE SET identity = profiles.identity || jsonb_build_object('summary', $2::text),
                                  updated_at = now()
                    """,
                    person_id, summary,
                )
                return True
            finally:
                if conn is not None:
                    await conn.close()
    except semantic_memory.PersonErasedError:
        raise
    except Exception as exc:
        # Preserve the legacy boolean contract, but make the failure observable
        # without logging person data or the profile summary.
        logging.getLogger(__name__).warning(
            "Profile storage write failed (%s)",
            type(exc).__name__,
        )
        return False
