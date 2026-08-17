from __future__ import annotations

import json

from .db import connect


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
        conn = await connect()
    except Exception:
        return ""
    try:
        parts: list[str] = []

        # Career DNA from the canonical profiles table.
        def _j(v, fallback=None):
            if fallback is None:
                fallback = {}
            if v is None:
                return fallback
            if isinstance(v, str):
                try:
                    return json.loads(v)
                except Exception:
                    return fallback
            return v

        prof = await conn.fetchrow(
            "SELECT identity, career_history, skills, development_gaps, "
            "career_map, scores, behavioral FROM profiles WHERE person_id=$1",
            person_id,
        )
        if prof:
            identity = _j(prof["identity"], {})
            career_history = _j(prof["career_history"], [])
            skills = _j(prof["skills"], [])
            gaps = _j(prof["development_gaps"], [])
            career_map = _j(prof["career_map"], {})
            scores = _j(prof["scores"], {})
            behavioral = _j(prof["behavioral"], {})

            lines = []
            if identity.get("name"):
                lines.append(f"{identity['name']}, {identity.get('current_title', '')} at {identity.get('current_company', '')}.")
                if identity.get("location"):
                    lines.append(f"Based in {identity['location']}.")
                if identity.get("current_salary"):
                    lines.append(f"Current compensation: {identity['current_salary'] // 100000} LPA, targeting {identity.get('target_salary', 0) // 100000} LPA.")
                if identity.get("languages"):
                    lines.append(f"Languages: {', '.join(identity['languages'])}.")
            for role in (career_history if isinstance(career_history, list) else []):
                end = role.get("end") or "present"
                lines.append(f"- {role.get('title','')} at {role.get('company','')} ({role.get('start','')}–{end}): {role.get('impact','')}")
            if skills:
                top = sorted(skills, key=lambda s: s.get("score", 0), reverse=True)[:6]
                lines.append("Core skills: " + ", ".join(f"{s['name']} ({s['score']}%)" for s in top))
            if gaps:
                lines.append("Development gaps: " + ", ".join(f"{g['area']} (current {g['current_pct']}%, target {g['target_pct']}%)" for g in gaps))
            if career_map.get("target_role"):
                lines.append(f"Target next role: {career_map['target_role']} (readiness {career_map.get('readiness_pct','')}%, timeline {career_map.get('timeline','')})")
                if career_map.get("stretch_role"):
                    lines.append(f"Stretch: {career_map['stretch_role']}. Long-term: {career_map.get('long_term_role', '')}")
            if scores:
                score_parts = [f"{k.replace('_', ' ').title()}: {v}%" for k, v in scores.items() if isinstance(v, (int, float))]
                if score_parts:
                    lines.append("Scores: " + ", ".join(score_parts))
            if behavioral.get("work_style"):
                lines.append(f"Work style: {behavioral['work_style']}. Motivation: {behavioral.get('motivation', '')}.")

            if lines:
                parts.append("Their background (Career DNA):\n" + "\n".join(lines))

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


async def set_profile(person_id: str, summary: str) -> bool:
    """Store a text summary into the profiles table identity section (upsert)."""
    if not person_id:
        return False
    try:
        conn = await connect()
    except Exception:
        return False
    try:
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
    except Exception:
        return False
    finally:
        await conn.close()


async def get_history(person_id: str, *, session_id: str | None = None, limit: int = 200) -> list[dict]:
    """Return conversation transcript (oldest→newest), optionally filtered by session."""
    if not person_id:
        return []
    try:
        conn = await connect()
    except Exception:
        return []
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
        await conn.close()


async def list_sessions(person_id: str, *, limit: int = 50) -> list[dict]:
    """Return distinct chat sessions with the first user message as title."""
    if not person_id:
        return []
    try:
        conn = await connect()
    except Exception:
        return []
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
        await conn.close()


async def write_turn(person_id: str, *, role: str, text: str, surface: str,
                     session_id: str | None = None) -> None:
    """Record one conversational turn to durable memory (best-effort, non-blocking caller)."""
    if not person_id or not text:
        return
    try:
        conn = await connect()
    except Exception:
        return
    try:
        await conn.execute(
            """
            INSERT INTO episodic_memory (person_id, session_id, surface, turn_type, content, occurred_at)
            VALUES ($1, $2, $3, 'conversation_turn', $4, now())
            """,
            person_id, session_id, surface,
            json.dumps({"role": role, "text": text}),
        )
    except Exception:
        pass
    finally:
        await conn.close()
