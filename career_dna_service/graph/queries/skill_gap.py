from __future__ import annotations

from ..neo4j_client import run_query


async def skill_gap_query(candidate_id: str, target_role: str) -> list[dict]:
    """
    Appendix D.2 — find skills the candidate is missing for the target role
    based on what comparable candidates at that role have.
    """
    # First get total number of people in target role for percentage calc
    count_result = await run_query(
        """
        MATCH (p:Person)-[:HELD_ROLE]->(r:Role)
        WHERE r.title_canonical = $target_role AND p.deleted_at IS NULL
        RETURN COUNT(DISTINCT p) AS total
        """,
        {"target_role": target_role},
    )
    total = count_result[0]["total"] if count_result else 0

    if total == 0:
        return []

    gaps = await run_query(
        """
        MATCH (target_peer:Person)-[:HELD_ROLE]->(r:Role)
        WHERE r.title_canonical = $target_role AND target_peer.deleted_at IS NULL
        MATCH (target_peer)-[hs:HAS_SKILL]->(s:Skill)
        WHERE hs.proficiency >= 0.6
        WITH target_peer,
             coalesce(s.taxonomy_id, s.canonical_id, s.id) AS skill_id,
             max(hs.proficiency) AS peer_proficiency
        WHERE skill_id IS NOT NULL
        WITH skill_id,
             COUNT(DISTINCT target_peer) AS peers_with_skill,
             AVG(peer_proficiency) AS avg_proficiency
        WHERE peers_with_skill >= ($total * 0.4)
        OPTIONAL MATCH (candidate:Person {id: $candidate_id})
          -[chs:HAS_SKILL]->(cs:Skill)
        WHERE coalesce(cs.taxonomy_id, cs.canonical_id, cs.id) = skill_id
        WITH skill_id, peers_with_skill, avg_proficiency,
             max(chs.proficiency) AS candidate_proficiency
        RETURN skill_id,
               peers_with_skill,
               peers_with_skill * 1.0 / $total AS prevalence,
               avg_proficiency AS required_proficiency,
               COALESCE(candidate_proficiency, 0.0) AS candidate_proficiency,
               CASE
                 WHEN candidate_proficiency IS NULL THEN 'missing'
                 WHEN candidate_proficiency < avg_proficiency - 0.2 THEN 'below_required'
                 ELSE 'adequate'
               END AS gap_status
        ORDER BY prevalence DESC
        LIMIT 10
        """,
        {
            "target_role": target_role,
            "candidate_id": candidate_id,
            "total": total,
        },
    )
    return gaps
