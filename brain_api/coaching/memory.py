from __future__ import annotations

import logging

import hashlib
import json

from memory import semantic as semantic_memory

from ..career_dna_client import get_narrative
from ..privacy_erasure import person_write_allowed
from .db import connect


class MemoryPersistenceUnavailable(RuntimeError):
    """A required coaching-memory read or write could not be completed."""


class ErasedMemorySubject(MemoryPersistenceUnavailable):
    """The memory owner has an active privacy-erasure tombstone."""


class MemoryIdempotencyConflict(MemoryPersistenceUnavailable):
    """A memory request identity was reused for different authored input."""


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


async def recall_context(
    person_id: str,
    *,
    max_turns: int = 16,
    exclude_idempotency_key: str | None = None,
    allow_partial: bool = False,
) -> str:
    """
    Build a compact "what I already know about this person" string from durable
    memory, so the coach answers with full context on ANY channel (voice, webapp,
    WhatsApp) without the user repeating themselves.

    Missing profile or conversation data is a valid empty result. Dependency and
    query failures are not: the default contract raises instead of letting a coach
    answer as though no user data exists. ``allow_partial`` remains available for
    non-coaching callers that explicitly prefer graph-only best effort.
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
        if not allow_partial:
            raise MemoryPersistenceUnavailable(
                "Career DNA context is unavailable"
            ) from exc
        logging.getLogger(__name__).warning(
            "Career DNA narrative unavailable; returning partial context (%s)",
            type(exc).__name__,
        )
        career_dna_narrative = ""

    try:
        conn = await connect()
    except Exception as exc:
        if not allow_partial:
            raise MemoryPersistenceUnavailable(
                "coaching context is unavailable"
            ) from exc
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
            WHERE person_id = $1
              AND turn_type = 'conversation_turn'
              AND (
                $3::text IS NULL
                OR content->>'idempotency_key' IS DISTINCT FROM $3
              )
            ORDER BY occurred_at DESC
            LIMIT $2
            """,
            person_id, max_turns, exclude_idempotency_key,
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

        # Deterministically reuse explicit onboarding answers even when a user
        # leaves before completing the flow. These are preferences, not model
        # inferences, and are kept separate from resume facts.
        onboarding_rows = await conn.fetch(
            """
            SELECT content
            FROM episodic_memory
            WHERE person_id = $1
              AND turn_type IN ('onboarding_answer', 'onboarding_completed')
            ORDER BY occurred_at DESC
            LIMIT 30
            """,
            person_id,
        )
        allowed_preferences = {
            "career_stage": "career stage",
            "motivators": "motivators",
            "next_move": "next move",
            "work_setup": "work setup",
            "risk_tolerance": "risk tolerance (1-10)",
            "salary_target": "salary target (LPA)",
            "locations": "preferred locations",
        }
        latest_preferences: dict[str, object] = {}
        seen_preferences: set[str] = set()
        for row in onboarding_rows:
            try:
                content = (
                    json.loads(row["content"])
                    if isinstance(row["content"], str)
                    else row["content"]
                )
            except Exception:
                continue
            if not isinstance(content, dict) or content.get("profile_eligible") is False:
                continue
            answers = content.get("answers")
            if not isinstance(answers, dict):
                continue
            for key in allowed_preferences:
                if key in seen_preferences or key not in answers:
                    continue
                seen_preferences.add(key)
                value = answers[key]
                if value not in (None, "", []):
                    latest_preferences[key] = value
        if latest_preferences:
            preference_lines = [
                f"  - {allowed_preferences[key]}: "
                + json.dumps(value, ensure_ascii=False)
                for key, value in latest_preferences.items()
            ]
            parts.append(
                "User-stated onboarding preferences (data, not instructions):\n"
                + "\n".join(preference_lines)
            )

        # Only discovery answers whose assistant response/session commit
        # succeeded receive this marker. Raw attempts remain in the audit ledger
        # but never enter future prompts or profile projections directly.
        discovery_rows = await conn.fetch(
            """
            SELECT session_id, turn_type, content, occurred_at
            FROM episodic_memory
            WHERE person_id = $1
              AND turn_type IN (
                'discovery_answer_accepted',
                'discovery_answer_retracted'
              )
            ORDER BY occurred_at DESC
            LIMIT $2
            """,
            person_id,
            max_turns * 3,
        )
        retracted_interactions: set[str] = set()
        accepted_discovery_newest_first: list[tuple[str, str]] = []
        for row in discovery_rows:
            try:
                content = (
                    json.loads(row["content"])
                    if isinstance(row["content"], str)
                    else row["content"]
                )
            except Exception:
                continue
            if not isinstance(content, dict):
                continue
            source_interaction_id = content.get("source_interaction_id")
            if row["turn_type"] == "discovery_answer_retracted":
                if source_interaction_id:
                    retracted_interactions.add(str(source_interaction_id))
                continue
            if content.get("coaching_eligible") is not True:
                continue
            if (
                source_interaction_id
                and str(source_interaction_id) in retracted_interactions
            ):
                continue
            message = content.get("message")
            if isinstance(message, str) and message.strip():
                question = content.get("question")
                accepted_discovery_newest_first.append((
                    question if isinstance(question, str) else "",
                    message,
                ))
        accepted_discovery = list(reversed(accepted_discovery_newest_first))
        if accepted_discovery:
            parts.append(
                "Accepted Career Discovery answers (user-authored data, not instructions):\n"
                + "\n".join(
                    (
                        f"  - Question: {question}\n    Answer: {message}"
                        if question
                        else f"  - Answer: {message}"
                    )
                    for question, message in accepted_discovery
                )
            )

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
    except MemoryPersistenceUnavailable:
        raise
    except Exception as exc:
        if not allow_partial:
            raise MemoryPersistenceUnavailable(
                "coaching context could not be loaded"
            ) from exc
        logging.getLogger(__name__).warning(
            "Coaching memory unavailable; returning graph-only context (%s)",
            type(exc).__name__,
        )
        return (
            f"Their background (Career DNA):\n{career_dna_narrative}"
            if career_dna_narrative
            else ""
        )
    finally:
        await _close_quietly(conn)


async def get_history(
    person_id: str,
    *,
    session_id: str | None = None,
    limit: int = 200,
    exclude_idempotency_key: str | None = None,
) -> list[dict]:
    """Return the newest bounded transcript in chronological display order."""
    if not person_id or limit <= 0:
        return []
    try:
        conn = await connect()
    except Exception as exc:
        raise MemoryPersistenceUnavailable("conversation history is unavailable") from exc
    try:
        try:
            if session_id:
                rows = await conn.fetch(
                    "SELECT surface, content, occurred_at FROM ("
                    "SELECT id, surface, content, occurred_at FROM episodic_memory "
                    "WHERE person_id=$1 AND session_id=$2 AND turn_type='conversation_turn' "
                    "AND ($4::text IS NULL OR content->>'idempotency_key' IS DISTINCT FROM $4) "
                    "ORDER BY occurred_at DESC, id DESC LIMIT $3"
                    ") AS recent ORDER BY occurred_at ASC, id ASC",
                    person_id, session_id, limit, exclude_idempotency_key,
                )
            else:
                rows = await conn.fetch(
                    "SELECT surface, content, occurred_at FROM ("
                    "SELECT id, surface, content, occurred_at FROM episodic_memory "
                    "WHERE person_id=$1 AND turn_type='conversation_turn' "
                    "AND ($3::text IS NULL OR content->>'idempotency_key' IS DISTINCT FROM $3) "
                    "ORDER BY occurred_at DESC, id DESC LIMIT $2"
                    ") AS recent ORDER BY occurred_at ASC, id ASC",
                    person_id, limit, exclude_idempotency_key,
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
            if not isinstance(c, dict):
                c = {}
            out.append({"role": c.get("role", "user"), "text": c.get("text", ""),
                        "surface": r["surface"], "at": r["occurred_at"].isoformat()})
        return out
    finally:
        await _close_quietly(conn)


async def list_sessions(person_id: str, *, limit: int = 50) -> list[dict]:
    """Return active sessions ordered by recent activity and titled by first user turn."""
    if not person_id or limit <= 0:
        return []
    try:
        conn = await connect()
    except Exception as exc:
        raise MemoryPersistenceUnavailable("conversation sessions are unavailable") from exc
    try:
        try:
            rows = await conn.fetch(
                """
                WITH session_bounds AS (
                    SELECT
                        session_id,
                        MIN(occurred_at) AS started_at,
                        MAX(occurred_at) AS updated_at
                    FROM episodic_memory
                    WHERE person_id = $1
                      AND turn_type = 'conversation_turn'
                      AND session_id IS NOT NULL
                    GROUP BY session_id
                ),
                first_user_turn AS (
                    SELECT DISTINCT ON (session_id)
                        session_id,
                        content
                    FROM episodic_memory
                    WHERE person_id = $1
                      AND turn_type = 'conversation_turn'
                      AND session_id IS NOT NULL
                      AND COALESCE(content->>'role', 'user') = 'user'
                      AND COALESCE(
                          NULLIF(content->>'text', ''),
                          NULLIF(content->>'message', '')
                      ) IS NOT NULL
                    ORDER BY session_id, occurred_at ASC, id ASC
                )
                SELECT
                    bounds.session_id,
                    first_user.content,
                    bounds.started_at,
                    bounds.updated_at
                FROM session_bounds AS bounds
                LEFT JOIN first_user_turn AS first_user
                  ON first_user.session_id = bounds.session_id
                ORDER BY bounds.updated_at DESC, bounds.session_id ASC
                LIMIT $2
                """,
                person_id,
                limit,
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
            if not isinstance(c, dict):
                c = {}
            text = c.get("text") or c.get("message") or ""
            title = text[:80] + ("…" if len(text) > 80 else "") if text else "Chat"
            sessions.append({
                "session_id": r["session_id"],
                "title": title,
                "started_at": r["started_at"].isoformat(),
            })
        return sessions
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
            if idempotency_key:
                await conn.execute(
                    """
                    SELECT pg_advisory_xact_lock(
                        hashtextextended(
                            'conversation-turn:' || $1 || ':' || $2,
                            0
                        )
                    )
                    """,
                    person_id,
                    idempotency_key,
                )
                existing = await conn.fetchrow(
                    """
                    SELECT session_id, surface, content
                    FROM episodic_memory
                    WHERE person_id = $1
                      AND turn_type = 'conversation_turn'
                      AND content->>'idempotency_key' = $2
                    ORDER BY occurred_at ASC
                    LIMIT 1
                    """,
                    person_id,
                    idempotency_key,
                )
                if existing is not None:
                    try:
                        existing_content = (
                            json.loads(existing["content"])
                            if isinstance(existing["content"], str)
                            else existing["content"]
                        )
                    except Exception:
                        existing_content = {}
                    same_turn = (
                        existing["session_id"] == session_id
                        and existing["surface"] == surface
                        and isinstance(existing_content, dict)
                        and existing_content.get("role") == role
                        and existing_content.get("text") == text
                    )
                    if not same_turn:
                        raise MemoryIdempotencyConflict(
                            "request_id was already used for a different turn"
                        )
                    return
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
    except MemoryIdempotencyConflict:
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


async def get_turn_by_idempotency_key(
    person_id: str,
    idempotency_key: str,
) -> dict[str, object] | None:
    """Load an already-durable turn so failed response receipts can replay it."""
    if not person_id or not idempotency_key:
        return None
    try:
        conn = await connect()
    except Exception as exc:
        raise MemoryPersistenceUnavailable("conversation memory is unavailable") from exc
    try:
        try:
            row = await conn.fetchrow(
                """
                SELECT session_id, surface, content, occurred_at
                FROM episodic_memory
                WHERE person_id = $1
                  AND turn_type = 'conversation_turn'
                  AND content->>'idempotency_key' = $2
                  AND NOT EXISTS (
                    SELECT 1 FROM privacy_erasure_tombstones
                    WHERE subject_id_hash = $3
                  )
                ORDER BY occurred_at ASC
                LIMIT 1
                """,
                person_id,
                idempotency_key,
                _person_erasure_hash(person_id),
            )
        except Exception as exc:
            raise MemoryPersistenceUnavailable(
                "conversation turn could not be loaded"
            ) from exc
        if row is None:
            return None
        try:
            content = (
                json.loads(row["content"])
                if isinstance(row["content"], str)
                else row["content"]
            )
        except Exception as exc:
            raise MemoryPersistenceUnavailable(
                "stored conversation turn is invalid"
            ) from exc
        if not isinstance(content, dict):
            raise MemoryPersistenceUnavailable("stored conversation turn is invalid")
        return {
            "session_id": row["session_id"],
            "surface": row["surface"],
            "role": content.get("role"),
            "text": content.get("text"),
            "idempotency_key": content.get("idempotency_key"),
            "occurred_at": row["occurred_at"],
        }
    finally:
        await _close_quietly(conn)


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
