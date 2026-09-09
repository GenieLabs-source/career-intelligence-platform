from __future__ import annotations

from ..neo4j_client import run_query


async def trajectory_query(
    current_role: str,
    current_seniority: str,
    target_role: str,
    max_years: int = 5,
    limit: int = 25,
) -> dict:
    """
    3-layer trajectory query — Career DNA System Design §6.3 + Appendix D.1.
    Layer 1: Exact title + seniority match           (confidence: high, basis: exact)
    Layer 2: Vector cosine similarity ≥ 0.85         (confidence: medium, basis: vector)
    Layer 3: Structural CareerStage fallback         (confidence: low, basis: structural)
    """

    # ── Layer 1: Exact match ─────────────────────────────────────────────────
    layer1 = await run_query(
        """
        MATCH (peer:Person)-[:HELD_ROLE]->(start:Role)
        WHERE start.title_canonical = $current_role
          AND start.seniority_band  = $current_seniority
          AND peer.deleted_at IS NULL
        MATCH (peer)-[:HELD_ROLE]->(end:Role)
        WHERE end.title_canonical = $target_role
          AND end.start_date > start.start_date
          AND duration.inDays(start.start_date, end.start_date) <= ($max_years * 365)
        MATCH (peer)-[hs:HAS_SKILL]->(s:Skill)
        RETURN peer.id AS person_id,
               duration.inDays(start.start_date, end.start_date) AS days_to_transition,
               COLLECT(DISTINCT coalesce(s.id, s.canonical_id))[..8] AS skills,
               1.0 AS match_confidence
        ORDER BY days_to_transition ASC
        LIMIT $limit
        """,
        {
            "current_role":    current_role,
            "current_seniority": current_seniority,
            "target_role":     target_role,
            "max_years":       max_years,
            "limit":           limit,
        },
    )

    if len(layer1) >= 5:
        return {
            "comparable_cases": layer1,
            "confidence": "high",
            "basis": "exact",
            "total_cases": len(layer1),
        }

    # ── Layer 2: Vector similarity (requires Role.title_embedding populated) ─
    layer2 = await _vector_trajectory(current_role, target_role, limit - len(layer1))
    combined = layer1 + layer2

    if len(combined) >= 5:
        return {
            "comparable_cases": combined[:limit],
            "confidence": "high" if len(combined) >= 10 else "medium",
            "basis": "vector",
            "total_cases": len(combined),
        }

    # ── Layer 3: Structural CareerStage fallback ──────────────────────────────
    layer3 = await run_query(
        """
        MATCH (peer:Person)-[:IN_CAREER_STAGE]->(cs:CareerStage)
        WHERE cs.is_current = false AND peer.deleted_at IS NULL
        MATCH (cs)-[:TRANSITIONED_TO]->(:CareerStage)<-[:IN_CAREER_STAGE]-(peer2:Person)
        WHERE peer2.deleted_at IS NULL
        MATCH (peer2)-[:HELD_ROLE]->(end:Role)
        WHERE end.title_canonical = $target_role
        RETURN DISTINCT peer2.id AS person_id,
               0 AS days_to_transition,
               [] AS skills,
               0.4 AS match_confidence
        LIMIT $limit
        """,
        {"target_role": target_role, "limit": limit},
    )

    all_cases = combined + layer3
    confidence = "medium" if len(all_cases) >= 5 else "low"
    basis = "exact" if layer1 else ("vector" if layer2 else "structural")

    return {
        "comparable_cases": all_cases[:limit],
        "confidence": confidence,
        "basis": basis,
        "total_cases": len(all_cases),
    }


async def _vector_trajectory(current_role: str, target_role: str, limit: int) -> list:
    """
    Layer 2: find peers whose start Role has a title_embedding within cosine distance 0.15
    (i.e. similarity ≥ 0.85) of current_role, and whose end Role matches target_role.
    Requires Role.title_embedding to be populated (Phase 4 embedding backfill).
    """
    try:
        # First: find the embedding vector for a canonical role matching current_role text
        seed = await run_query(
            """
            MATCH (r:Role)
            WHERE r.title_canonical = $title AND r.title_embedding IS NOT NULL
            RETURN r.title_embedding AS vec LIMIT 1
            """,
            {"title": current_role},
        )
        if not seed or seed[0].get("vec") is None:
            return []

        vec = seed[0]["vec"]

        results = await run_query(
            """
            CALL db.index.vector.queryNodes('role_embedding', $k, $vec)
            YIELD node AS start_role, score
            WHERE score >= 0.85
            MATCH (peer:Person)-[:HELD_ROLE]->(start_role)
            WHERE peer.deleted_at IS NULL
            MATCH (peer)-[:HELD_ROLE]->(end:Role)
            WHERE end.title_canonical = $target_role
            RETURN DISTINCT peer.id AS person_id,
                   0 AS days_to_transition,
                   [] AS skills,
                   score AS match_confidence
            LIMIT $limit
            """,
            {"vec": vec, "k": 50, "target_role": target_role, "limit": limit},
        )
        return results
    except Exception:
        # Vector index not yet populated or query failed — silent fallback
        return []
