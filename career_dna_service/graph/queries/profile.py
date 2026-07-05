from __future__ import annotations

"""
Career DNA full profile read — surfaces all graph data for a person.
Used by the candidate profile dashboard.
"""

from ..neo4j_client import run_query


async def get_full_profile(person_id: str) -> dict:
    """Read every Career DNA node for a person and return structured profile."""

    # ── Roles ──────────────────────────────────────────────────────────────────
    roles = await run_query("""
        MATCH (p:Person {id: $pid})-[:HELD_ROLE]->(r:Role)
        RETURN r.id AS id, r.title AS title, r.title_canonical AS canonical, r.company AS company,
               r.seniority_band AS seniority, toString(r.start_date) AS start_date,
               toString(r.end_date) AS end_date, r.is_current AS is_current,
               r.description AS description
        ORDER BY r.start_date DESC
    """, {"pid": person_id})

    # ── Skills ─────────────────────────────────────────────────────────────────
    skills = await run_query("""
        MATCH (p:Person {id: $pid})-[hs:HAS_SKILL]->(s:Skill)
        RETURN s.canonical_id AS id, s.display_name AS name, s.category AS category,
               hs.confidence AS confidence, hs.source AS source
        ORDER BY hs.confidence DESC
    """, {"pid": person_id})

    # ── Education ──────────────────────────────────────────────────────────────
    education = await run_query("""
        MATCH (p:Person {id: $pid})-[:HAS_EDUCATION]->(e:Education)
        RETURN e.institution AS institution, e.degree AS degree, e.field AS field,
               toString(e.graduation_year) AS year
        ORDER BY e.graduation_year DESC
    """, {"pid": person_id})

    # ── Achievements ───────────────────────────────────────────────────────────
    achievements = await run_query("""
        MATCH (p:Person {id: $pid})-[:HAS_ACHIEVEMENT]->(a:Achievement)
        RETURN a.description AS description, a.metric AS metric, a.impact AS impact,
               a.confidence AS confidence, a.verification_status AS status
        ORDER BY a.confidence DESC
    """, {"pid": person_id})

    # ── Goals ──────────────────────────────────────────────────────────────────
    goals = await run_query("""
        MATCH (p:Person {id: $pid})-[:HAS_GOAL]->(g:Goal)
        RETURN g.description AS description, g.target_role AS target_role,
               g.timeline_years AS timeline_years, g.priority AS priority
        ORDER BY g.priority ASC
    """, {"pid": person_id})

    # ── Motivators ─────────────────────────────────────────────────────────────
    motivators = await run_query("""
        MATCH (p:Person {id: $pid})-[:MOTIVATED_BY]->(m:Motivator)
        RETURN m.type AS type, m.description AS description, m.strength AS strength
        ORDER BY m.strength DESC
    """, {"pid": person_id})

    # ── Work Style ─────────────────────────────────────────────────────────────
    work_style = await run_query("""
        MATCH (p:Person {id: $pid})-[:HAS_WORK_STYLE]->(ws:WorkStyle)
        RETURN ws.dimension AS dimension, ws.value AS value, ws.description AS description
    """, {"pid": person_id})

    # ── Constraints ────────────────────────────────────────────────────────────
    constraints = await run_query("""
        MATCH (p:Person {id: $pid})-[:HAS_CONSTRAINT]->(c:Constraint)
        RETURN c.type AS type, c.description AS description, c.is_hard AS is_hard
    """, {"pid": person_id})

    # ── Hidden Strengths ───────────────────────────────────────────────────────
    hidden_strengths = await run_query("""
        MATCH (p:Person {id: $pid})-[:HAS_HIDDEN_STRENGTH]->(hs:HiddenStrength)
        RETURN hs.description AS description, hs.evidence AS evidence
    """, {"pid": person_id})

    # ── Defining Stories ───────────────────────────────────────────────────────
    defining_stories = await run_query("""
        MATCH (p:Person {id: $pid})-[:HAS_DEFINING_STORY]->(ds:DefiningStory)
        RETURN ds.story AS story, ds.lesson AS lesson, ds.era AS era
    """, {"pid": person_id})

    # ── Platform Connections ───────────────────────────────────────────────────
    platforms = await run_query("""
        MATCH (p:Person {id: $pid})-[:CONNECTED_TO]->(pc:PlatformConnection)
        RETURN pc.platform AS platform, pc.username AS username,
               pc.verified AS verified, pc.confidence AS confidence,
               toString(pc.connected_at) AS connected_at
    """, {"pid": person_id})

    # ── Proof of Work ──────────────────────────────────────────────────────────
    proof = await run_query("""
        MATCH (p:Person {id: $pid})-[:HAS_PROOF]->(pw:ProofOfWork)
        RETURN pw.platform AS platform, pw.title AS title, pw.url AS url,
               pw.description AS description, pw.stars AS stars,
               pw.language AS language, pw.confidence AS confidence,
               pw.verified AS verified
        ORDER BY pw.stars DESC
        LIMIT 20
    """, {"pid": person_id})

    # ── DNA score summary ──────────────────────────────────────────────────────
    total_nodes = (
        len(roles) + len(skills) + len(education) + len(achievements) +
        len(goals) + len(motivators) + len(proof) + len(platforms)
    )
    completeness = min(100, round(total_nodes / 30 * 100))  # ~30 nodes = 100%

    return {
        "person_id": person_id,
        "completeness_pct": completeness,
        "roles": roles,
        "skills": skills,
        "education": education,
        "achievements": achievements,
        "goals": goals,
        "motivators": motivators,
        "work_style": work_style,
        "constraints": constraints,
        "hidden_strengths": hidden_strengths,
        "defining_stories": defining_stories,
        "platforms": platforms,
        "proof_of_work": proof,
        "summary": {
            "total_roles": len(roles),
            "total_skills": len(skills),
            "current_role": next((r for r in roles if r.get("is_current")), roles[0] if roles else None),
            "top_skills": [s["name"] for s in skills[:8]],
            "has_goals": len(goals) > 0,
            "proof_count": len(proof),
        },
    }


async def get_career_narrative(person_id: str) -> str:
    """Generate a Career DNA summary string for use as LLM context."""
    profile = await get_full_profile(person_id)
    lines = []
    current = profile["summary"].get("current_role")
    if current:
        lines.append(f"Current: {current.get('title', '')} at {current.get('company', '')}")
    if profile["roles"]:
        past = [r for r in profile["roles"] if not r.get("is_current")][:3]
        if past:
            lines.append("Past: " + ", ".join(f"{r.get('title','')} at {r.get('company','')}" for r in past))
    if profile["summary"]["top_skills"]:
        lines.append("Skills: " + ", ".join(profile["summary"]["top_skills"]))
    if profile["goals"]:
        g = profile["goals"][0]
        lines.append(f"Goal: {g.get('description', '')} in {g.get('timeline_years', '?')} years")
    if profile["motivators"]:
        lines.append("Motivators: " + ", ".join(m.get("type", "") for m in profile["motivators"][:3]))
    return " | ".join(lines)
