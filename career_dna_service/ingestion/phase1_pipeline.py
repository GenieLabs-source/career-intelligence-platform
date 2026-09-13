"""
Phase 1 — MCQ Ingestion Pipeline
Writes gamified onboarding answers (career stage, motivators, risk tolerance,
salary expectation, work setup, locations, next move) as spec-compliant
Career DNA graph nodes in Neo4j.

These nodes are later enriched (not duplicated) by the discovery pipeline.
"""

from __future__ import annotations

from typing import Any

from memory import semantic as semantic_memory

from ..graph.neo4j_client import run_write_batch


async def ingest_phase1(
    *,
    person_id: str,
    career_stage: str = "",
    motivators: list[str] | None = None,
    next_move: str = "",
    work_setup: str | list[str] = "",
    risk_tolerance: int | float | None = None,
    salary_target: int | float | None = None,
    current_salary: int | float | None = None,
    locations: str | list[str] = "",
    name: str = "",
    title: str = "",
    company: str = "",
    source_interaction_id: str | None = None,
    submitted_fields: set[str] | None = None,
) -> dict[str, Any]:
    """Write Phase 1 MCQ data as typed Career DNA graph nodes."""

    statements: list[tuple[str, dict[str, Any] | None]] = []
    explicitly_submitted = set(submitted_fields or ())
    work_setups = _normalize_work_setups(work_setup)
    location_list = _normalize_string_list(locations)

    def provenance(field_path: str) -> dict[str, Any]:
        values: dict[str, Any] = {
            "assertion_status": "user_asserted",
            "source_field_path": field_path,
        }
        if source_interaction_id:
            values["source_interaction_id"] = source_interaction_id
        return values

    # Ensure Person node exists
    statements.append((
        """
        MERGE (p:Person {id: $person_id})
        SET p.name = CASE WHEN $name <> '' THEN $name ELSE coalesce(p.name, '') END,
            p.updated_at = datetime()
        """,
        {"person_id": person_id, "name": name},
    ))

    # CareerStage node
    if career_stage:
        statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (cs:CareerStage {person_id: $person_id})
            SET cs.stage = $stage,
                cs.source = 'phase1_mcq',
                cs.schema_version = 2,
                cs += $provenance,
                cs.updated_at = datetime()
            MERGE (p)-[:IN_CAREER_STAGE]->(cs)
            """,
            {
                "person_id": person_id,
                "stage": career_stage,
                "provenance": provenance("career_stage"),
            },
        ))
    elif "career_stage" in explicitly_submitted:
        statements.append((
            """
            MATCH (p:Person {id: $person_id})-[:IN_CAREER_STAGE]->(cs:CareerStage)
            DETACH DELETE cs
            """,
            {"person_id": person_id},
        ))

    # SalaryExpectation node
    if salary_target and salary_target > 0:
        statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (se:SalaryExpectation {person_id: $person_id})
            SET se.target_lpa = $target,
                se.currency = 'INR',
                se.source = 'phase1_mcq',
                se.schema_version = 2,
                se += $provenance,
                se.updated_at = datetime()
            MERGE (p)-[:HAS_SALARY_EXPECTATION]->(se)
            """,
            {
                "person_id": person_id,
                "target": float(salary_target),
                "provenance": provenance("salary_target"),
            },
        ))
    elif "salary_target" in explicitly_submitted:
        statements.append((
            """
            MATCH (p:Person {id: $person_id})-[:HAS_SALARY_EXPECTATION]
                  ->(se:SalaryExpectation)
            DETACH DELETE se
            """,
            {"person_id": person_id},
        ))

    # Current pay sits on the same node as the target so one read gives the
    # growth signal. It is written and cleared on its own field, with its own
    # provenance, so it never disturbs the target's.
    if current_salary and current_salary > 0:
        statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (se:SalaryExpectation {person_id: $person_id})
            SET se.current_lpa = $current,
                se.current_lpa_source_field_path = 'current_salary',
                se.current_lpa_source_interaction_id = $source_interaction_id,
                se.currency = 'INR',
                se.schema_version = 2,
                se.updated_at = datetime()
            MERGE (p)-[:HAS_SALARY_EXPECTATION]->(se)
            """,
            {
                "person_id": person_id,
                "current": float(current_salary),
                "source_interaction_id": source_interaction_id,
            },
        ))
    elif "current_salary" in explicitly_submitted:
        statements.append((
            """
            MATCH (p:Person {id: $person_id})-[:HAS_SALARY_EXPECTATION]
                  ->(se:SalaryExpectation)
            REMOVE se.current_lpa, se.current_lpa_source_field_path,
                   se.current_lpa_source_interaction_id
            """,
            {"person_id": person_id},
        ))

    # Aspiration / Goal node from next_move
    if next_move:
        statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (a:Aspiration {person_id: $person_id, source: 'phase1_mcq'})
            SET a.next_move = $next_move,
                a.schema_version = 2,
                a += $provenance,
                a.updated_at = datetime()
            MERGE (p)-[:ASPIRES_TO]->(a)
            """,
            {
                "person_id": person_id,
                "next_move": next_move,
                "provenance": provenance("next_move"),
            },
        ))
    elif "next_move" in explicitly_submitted:
        statements.append((
            """
            MATCH (p:Person {id: $person_id})-[:ASPIRES_TO]
                  ->(a:Aspiration {source: 'phase1_mcq'})
            DETACH DELETE a
            """,
            {"person_id": person_id},
        ))

    # BehavioralProfile node from work_setup + risk_tolerance
    risk_label = _risk_label(risk_tolerance)
    if work_setups or risk_label:
        props: dict[str, Any] = {
            "person_id": person_id,
            "source": "phase1_mcq",
            "schema_version": 2,
            "assertion_status": "user_asserted",
        }
        if source_interaction_id:
            if work_setups:
                props["work_setup_source_interaction_id"] = source_interaction_id
            if risk_label:
                props["risk_source_interaction_id"] = source_interaction_id
        if work_setups:
            # Preserve every explicit selection for the new multi-select while
            # retaining a scalar for readers built against the original schema.
            props["work_setups"] = work_setups
            props["remote_preference"] = (
                work_setups[0] if len(work_setups) == 1 else "flexible"
            )
            props["work_setup_source_field_path"] = "work_setup"
        if risk_label:
            props["risk_tolerance"] = risk_label
            props["risk_source_field_path"] = "risk_tolerance"
        statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (bp:BehavioralProfile {person_id: $person_id})
            SET bp += $props,
                bp.updated_at = datetime()
            MERGE (p)-[:HAS_BEHAVIORAL_PROFILE]->(bp)
            """,
            {"person_id": person_id, "props": props},
        ))
    if "work_setup" in explicitly_submitted and not work_setups:
        statements.append((
            """
            MATCH (:Person {id: $person_id})-[:HAS_BEHAVIORAL_PROFILE]
                  ->(bp:BehavioralProfile)
            REMOVE bp.work_setups,
                   bp.remote_preference,
                   bp.work_setup_source_field_path,
                   bp.work_setup_source_interaction_id
            """,
            {"person_id": person_id},
        ))
    if "risk_tolerance" in explicitly_submitted and not risk_label:
        statements.append((
            """
            MATCH (:Person {id: $person_id})-[:HAS_BEHAVIORAL_PROFILE]
                  ->(bp:BehavioralProfile)
            REMOVE bp.risk_tolerance,
                   bp.risk_source_field_path,
                   bp.risk_source_interaction_id
            """,
            {"person_id": person_id},
        ))

    # PersonalConstraint node from locations
    if location_list:
        statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (pc:PersonalConstraint {person_id: $person_id, source: 'phase1_mcq'})
            SET pc.locations = $locations,
                pc.schema_version = 2,
                pc += $provenance,
                pc.updated_at = datetime()
            MERGE (p)-[:CONSTRAINED_BY]->(pc)
            """,
            {
                "person_id": person_id,
                "locations": location_list,
                "provenance": provenance("locations"),
            },
        ))
    elif "locations" in explicitly_submitted:
        statements.append((
            """
            MATCH (p:Person {id: $person_id})-[:CONSTRAINED_BY]
                  ->(pc:PersonalConstraint {source: 'phase1_mcq'})
            DETACH DELETE pc
            """,
            {"person_id": person_id},
        ))

    # Motivator nodes
    if motivators:
        statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (mo:Motivator {person_id: $person_id, source: 'phase1_mcq'})
            SET mo.primary_drivers = $drivers,
                mo.schema_version = 2,
                mo += $provenance,
                mo.updated_at = datetime()
            MERGE (p)-[:HAS_MOTIVATOR]->(mo)
            """,
            {
                "person_id": person_id,
                "drivers": motivators,
                "provenance": provenance("motivators"),
            },
        ))
    elif "motivators" in explicitly_submitted:
        statements.append((
            """
            MATCH (p:Person {id: $person_id})-[:HAS_MOTIVATOR]
                  ->(mo:Motivator {source: 'phase1_mcq'})
            DETACH DELETE mo
            """,
            {"person_id": person_id},
        ))

    if not statements:
        return {"status": "skipped", "reason": "no_data"}

    # Keep graph writes serialized with account erasure. Without the durable
    # PostgreSQL guard, a delayed onboarding request can recreate Career DNA
    # immediately after the person's deletion barrier has been established.
    async with semantic_memory.person_ingestion_guard(person_id):
        await run_write_batch(statements)

    nodes_written = []
    if career_stage:
        nodes_written.append("CareerStage")
    if (salary_target and salary_target > 0) or (current_salary and current_salary > 0):
        nodes_written.append("SalaryExpectation")
    if next_move:
        nodes_written.append("Aspiration")
    if work_setups or risk_label:
        nodes_written.append("BehavioralProfile")
    if location_list:
        nodes_written.append("PersonalConstraint")
    if motivators:
        nodes_written.append("Motivator")

    return {
        "status": "ok",
        "person_id": person_id,
        "nodes_written": nodes_written,
    }


def _risk_label(value: int | float | None) -> str:
    if isinstance(value, (int, float)):
        if value <= 3:
            return "low"
        elif value <= 7:
            return "medium"
        else:
            return "high"
    return ""


def _normalize_work_setup(raw: str) -> str:
    low = raw.lower().strip()
    if "remote" in low and "hybrid" not in low:
        return "remote"
    if "hybrid" in low:
        return "hybrid"
    if "office" in low or "onsite" in low or "on-site" in low:
        return "onsite"
    if low == "flexible":
        return "flexible"
    # Unknown client values stay in the immutable interaction record, but are
    # not promoted into a different structured preference by guesswork.
    return ""


def _normalize_work_setups(raw: str | list[str]) -> list[str]:
    """Normalize old scalar and new multi-select work setup answers."""

    normalized: list[str] = []
    for value in _normalize_string_list(raw):
        work_setup = _normalize_work_setup(value)
        if work_setup and work_setup not in normalized:
            normalized.append(work_setup)
    return normalized


def _normalize_string_list(raw: str | list[str]) -> list[str]:
    """Trim, de-duplicate, and preserve order for scalar or list answers."""

    values = raw.split(",") if isinstance(raw, str) else raw
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        clean = value.strip()
        key = clean.casefold()
        if clean and key not in seen:
            normalized.append(clean)
            seen.add(key)
    return normalized
