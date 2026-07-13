from __future__ import annotations

"""
Pipeline 4 — Outcome Ingestion
Records what happened after a candidate applied: interview stages, offers, rejections, hires.
This closes the feedback loop that powers:
  - Application Tracker (status counters + timeline)
  - Rejection Analysis (why rejected)
  - Offer Negotiation workspace (offer_evaluation with real data)
  - Career Intelligence (salary growth, Business Intelligence scoring)
  - Achievement verification (tenure, promotion validation)
"""

from typing import Any
import uuid

from ..graph.neo4j_client import run_write, run_query

# ── Outcome types ─────────────────────────────────────────────────────────────

VALID_OUTCOME_TYPES = {
    # Application lifecycle
    "applied",
    "viewed",         # company viewed the profile
    "shortlisted",
    "interview_scheduled",
    "interview_completed",
    "technical_round",
    "hr_round",
    "offer_received",
    "offer_accepted",
    "offer_declined",
    "hired",
    "rejected",
    "ghosted",        # no response after N days
    "withdrew",       # candidate withdrew application
    # Post-hire
    "promoted",
    "left_role",
    "terminated",
}

TERMINAL_STATUSES = {"offer_accepted", "offer_declined", "hired", "rejected", "ghosted", "withdrew"}


# ── Public API ────────────────────────────────────────────────────────────────

async def record_outcome(
    person_id: str,
    application_id: str,
    outcome_type: str,
    company: str,
    job_title: str,
    metadata: dict | None = None,
) -> dict[str, Any]:
    """
    Record a single outcome event for a job application.
    Creates or updates the Application node and appends an OutcomeEvent.
    """
    if outcome_type not in VALID_OUTCOME_TYPES:
        raise ValueError(
            f"Unknown outcome type '{outcome_type}'. "
            f"Valid types: {sorted(VALID_OUTCOME_TYPES)}"
        )

    meta = metadata or {}
    event_id = str(uuid.uuid4())

    # Upsert Application node and create OutcomeEvent
    await run_write(
        """
        MERGE (p:Person {id: $person_id})

        MERGE (app:Application {id: $application_id})
        ON CREATE SET
            app.person_id       = $person_id,
            app.company         = $company,
            app.job_title       = $job_title,
            app.current_status  = $outcome_type,
            app.applied_at      = datetime(),
            app.updated_at      = datetime(),
            app.schema_version  = 1
        ON MATCH SET
            app.current_status  = $outcome_type,
            app.updated_at      = datetime()

        MERGE (p)-[:HAS_APPLICATION]->(app)

        CREATE (ev:OutcomeEvent {
            id:             $event_id,
            outcome_type:   $outcome_type,
            occurred_at:    datetime(),
            salary_offered: $salary_offered,
            ctc_inr:        $ctc_inr,
            ctc_usd:        $ctc_usd,
            rejection_stage:$rejection_stage,
            rejection_reason:$rejection_reason,
            interviewer_feedback: $interviewer_feedback,
            notes:          $notes,
            schema_version: 1
        })
        MERGE (app)-[:HAS_EVENT]->(ev)
        """,
        {
            "person_id": person_id,
            "application_id": application_id,
            "company": company,
            "job_title": job_title,
            "outcome_type": outcome_type,
            "event_id": event_id,
            "salary_offered": meta.get("salary_offered"),
            "ctc_inr": meta.get("ctc_inr"),
            "ctc_usd": meta.get("ctc_usd"),
            "rejection_stage": meta.get("rejection_stage"),
            "rejection_reason": meta.get("rejection_reason"),
            "interviewer_feedback": meta.get("interviewer_feedback"),
            "notes": meta.get("notes"),
        },
    )

    # If rejection, tag it on the person for rejection_analysis
    if outcome_type == "rejected":
        await run_write(
            """
            MATCH (p:Person {id: $person_id})
            MERGE (r:RejectionRecord {person_id: $person_id, application_id: $application_id})
            SET r.company           = $company,
                r.job_title         = $job_title,
                r.rejection_stage   = $stage,
                r.rejection_reason  = $reason,
                r.feedback          = $feedback,
                r.rejected_at       = datetime(),
                r.schema_version    = 1
            MERGE (p)-[:HAS_REJECTION]->(r)
            """,
            {
                "person_id": person_id,
                "application_id": application_id,
                "company": company,
                "job_title": job_title,
                "stage": meta.get("rejection_stage"),
                "reason": meta.get("rejection_reason"),
                "feedback": meta.get("interviewer_feedback"),
            },
        )

    # If offer accepted/hired, create a SalaryRecord for career intelligence
    if outcome_type in ("offer_accepted", "hired") and (meta.get("ctc_inr") or meta.get("ctc_usd")):
        await run_write(
            """
            MATCH (p:Person {id: $person_id})
            MERGE (s:SalaryRecord {person_id: $person_id, application_id: $application_id})
            SET s.company       = $company,
                s.job_title     = $job_title,
                s.ctc_inr       = $ctc_inr,
                s.ctc_usd       = $ctc_usd,
                s.effective_at  = datetime(),
                s.source        = 'outcome_ingestion',
                s.schema_version = 1
            MERGE (p)-[:HAS_SALARY_RECORD]->(s)
            """,
            {
                "person_id": person_id,
                "application_id": application_id,
                "company": company,
                "job_title": job_title,
                "ctc_inr": meta.get("ctc_inr"),
                "ctc_usd": meta.get("ctc_usd"),
            },
        )

    return {
        "status": "ok",
        "application_id": application_id,
        "event_id": event_id,
        "person_id": person_id,
        "outcome_type": outcome_type,
        "is_terminal": outcome_type in TERMINAL_STATUSES,
    }


async def get_application_tracker(person_id: str) -> dict[str, Any]:
    """
    Return full application tracker for a person:
    - Status counters
    - Per-application timeline
    - Rejection pattern summary
    """
    rows = await run_query(
        """
        MATCH (p:Person {id: $person_id})-[:HAS_APPLICATION]->(app:Application)
        OPTIONAL MATCH (app)-[:HAS_EVENT]->(ev:OutcomeEvent)
        WITH app, collect({
            outcome_type:        ev.outcome_type,
            occurred_at:         toString(ev.occurred_at),
            rejection_stage:     ev.rejection_stage,
            rejection_reason:    ev.rejection_reason,
            interviewer_feedback:ev.interviewer_feedback
        }) AS events
        RETURN {
            id:             app.id,
            company:        app.company,
            job_title:      app.job_title,
            current_status: app.current_status,
            applied_at:     toString(app.applied_at),
            updated_at:     toString(app.updated_at)
        } AS application, events
        ORDER BY app.applied_at DESC
        """,
        {"person_id": person_id},
    )

    applications = []
    status_counts: dict[str, int] = {}

    for row in rows:
        app = dict(row["application"])
        app["events"] = sorted(
            [dict(e) for e in row["events"]],
            key=lambda x: str(x.get("occurred_at", "")),
        )
        applications.append(app)

        status = app.get("current_status", "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1

    # Rejection pattern summary
    rejection_stages: dict[str, int] = {}
    for app in applications:
        if app.get("current_status") == "rejected":
            for ev in app["events"]:
                if ev.get("outcome_type") == "rejected" and ev.get("rejection_stage"):
                    stage = ev["rejection_stage"]
                    rejection_stages[stage] = rejection_stages.get(stage, 0) + 1

    return {
        "person_id": person_id,
        "total_applications": len(applications),
        "status_counts": status_counts,
        "applications": applications,
        "rejection_pattern": {
            "total_rejections": status_counts.get("rejected", 0),
            "by_stage": rejection_stages,
            "most_common_stage": max(rejection_stages, key=rejection_stages.get) if rejection_stages else None,
        },
    }


async def get_rejection_history(person_id: str) -> list[dict]:
    """Return all rejection records for rejection_analysis agent."""
    rows = await run_query(
        """
        MATCH (p:Person {id: $person_id})-[:HAS_REJECTION]->(r:RejectionRecord)
        RETURN {
            application_id:  r.application_id,
            company:         r.company,
            job_title:       r.job_title,
            rejection_stage: r.rejection_stage,
            rejection_reason:r.rejection_reason,
            feedback:        r.feedback,
            rejected_at:     toString(r.rejected_at)
        } AS r
        ORDER BY r.rejected_at DESC
        """,
        {"person_id": person_id},
    )
    return [dict(r["r"]) for r in rows]
