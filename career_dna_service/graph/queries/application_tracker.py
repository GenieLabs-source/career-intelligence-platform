from __future__ import annotations

"""
Application tracker queries — reads Pipeline 4 data from Neo4j.
Surfaces status counts, timelines, and per-application insights.
"""

from ..neo4j_client import run_query


async def get_tracker_summary(person_id: str) -> dict:
    """Status counters + recent applications."""

    counts = await run_query("""
        MATCH (p:Person {id: $pid})-[:APPLIED_TO]->(a:Application)
        RETURN a.status AS status, count(a) AS cnt
    """, {"pid": person_id})

    status_map = {r["status"]: r["cnt"] for r in counts}

    applications = await run_query("""
        MATCH (p:Person {id: $pid})-[:APPLIED_TO]->(a:Application)
        OPTIONAL MATCH (a)-[:HAD_EVENT]->(e:OutcomeEvent)
        WITH a, COLLECT({
            type: e.outcome_type,
            date: toString(e.occurred_at),
            notes: e.notes
        }) AS events
        RETURN a.id AS id, a.company AS company, a.job_title AS job_title,
               a.status AS status, toString(a.applied_at) AS applied_at,
               a.source AS source, a.jd_id AS jd_id,
               events
        ORDER BY a.applied_at DESC
        LIMIT 50
    """, {"pid": person_id})

    return {
        "person_id": person_id,
        "status_counts": {
            "applied":   status_map.get("applied", 0),
            "screening": status_map.get("screening", 0),
            "interview": status_map.get("interview", 0) + status_map.get("technical_interview", 0),
            "offer":     status_map.get("offer_received", 0),
            "rejected":  status_map.get("rejected", 0) + status_map.get("ghosted", 0),
            "hired":     status_map.get("hired", 0),
            "withdrawn": status_map.get("withdrawn", 0),
        },
        "total": sum(status_map.values()),
        "applications": applications,
    }


async def get_application_detail(
    person_id: str,
    application_id: str,
) -> dict | None:
    """Full detail for a single application including all events."""
    rows = await run_query("""
        MATCH (:Person {id: $pid})-[:APPLIED_TO]->(a:Application {id: $aid})
        OPTIONAL MATCH (a)-[:HAD_EVENT]->(e:OutcomeEvent)
        OPTIONAL MATCH (a)-[:HAS_REJECTION]->(rr:RejectionRecord)
        OPTIONAL MATCH (a)-[:HAS_SALARY]->(sr:SalaryRecord)
        WITH a,
             COLLECT(DISTINCT {type: e.outcome_type, date: toString(e.occurred_at), notes: e.notes}) AS events,
             COLLECT(DISTINCT {reason: rr.reason, stage: rr.stage, feedback: rr.feedback}) AS rejections,
             COLLECT(DISTINCT {base: sr.base_salary, total: sr.total_ctc, currency: sr.currency}) AS salaries
        RETURN a.id AS id, a.company AS company, a.job_title AS job_title,
               a.status AS status, toString(a.applied_at) AS applied_at,
               a.source AS source, events, rejections, salaries
    """, {"pid": person_id, "aid": application_id})
    return dict(rows[0]) if rows else None


async def get_pipeline_stats(person_id: str) -> dict:
    """Funnel stats: applied → offer conversion, avg days per stage."""
    funnel = await run_query("""
        MATCH (p:Person {id: $pid})-[:APPLIED_TO]->(a:Application)
        WITH a.status AS status, count(a) AS cnt
        RETURN status, cnt
        ORDER BY cnt DESC
    """, {"pid": person_id})

    rejection_reasons = await run_query("""
        MATCH (p:Person {id: $pid})-[:APPLIED_TO]->(a:Application)-[:HAS_REJECTION]->(r:RejectionRecord)
        RETURN r.reason AS reason, count(r) AS cnt
        ORDER BY cnt DESC
        LIMIT 5
    """, {"pid": person_id})

    return {
        "funnel": [dict(r) for r in funnel],
        "top_rejection_reasons": [dict(r) for r in rejection_reasons],
    }
