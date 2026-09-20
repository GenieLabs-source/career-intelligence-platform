"""
Career DNA full profile read — surfaces all graph data for a person.
Used by the candidate profile dashboard.
"""

from __future__ import annotations

import asyncio

import json

from ..neo4j_client import run_query
from ...work_history import current_position, payload as positions_payload, positions, projects


class PersonNotFoundError(LookupError):
    """Raised when a profile identity is absent or has been tombstoned."""


def _identity_from_snapshot(snapshot: dict) -> dict:
    """Who this profile is about, and which source the name came from.

    Onboarding writes the account's name onto the Person. The resume names its
    own subject, and that is the person the page and the coach should address -
    the two differ whenever someone signs in with one account and uploads a
    resume for themselves under another name, which is exactly when a greeting
    by the wrong name is most jarring. A name the person typed into Edit
    Profile outranks both.
    """
    account_name = snapshot.get("account_name") or None
    resume_name = snapshot.get("resume_name") or None
    if snapshot.get("name_source") == "user" and account_name:
        name, source = account_name, "user"
    elif resume_name:
        name, source = resume_name, "resume"
    else:
        name, source = account_name, "account" if account_name else None
    return {
        "name": name,
        "name_source": source,
        "current_title": snapshot.get("current_title") or None,
        "current_company": snapshot.get("current_company") or None,
        "sector": snapshot.get("sector") or None,
        "current_salary": snapshot.get("current_salary"),
        "location": snapshot.get("location") or None,
    }


async def _active_person_snapshot(person_id: str) -> dict:
    rows = await run_query("""
        OPTIONAL MATCH (p:Person {id: $pid})
        OPTIONAL MATCH (p)-[:HAS_RESUME_SOURCE]->(s:ResumeSource)
        WHERE s.content_sha256 = p.current_resume_fingerprint
        RETURN p.current_resume_fingerprint AS current_resume_fingerprint,
               p.current_resume_upload_order AS resume_version,
               toString(s.updated_at) AS resume_updated_at,
               p.name AS account_name,
               p.resume_name AS resume_name,
               p.name_source AS name_source,
               p.current_title AS current_title,
               p.current_company AS current_company,
               p.sector AS sector,
               p.current_salary AS current_salary,
               p.location AS location,
               CASE
                 WHEN p IS NULL OR p.deleted_at IS NOT NULL THEN false
                 ELSE true
               END AS is_active
    """, {"pid": person_id})

    # OPTIONAL MATCH always returns one row in Neo4j. The empty-row fallback
    # keeps lightweight query doubles used by the focused reader tests working.
    snapshot = rows[0] if rows else {}
    if snapshot.get("is_active") is False:
        raise PersonNotFoundError(f"Person {person_id!r} not found")
    return snapshot


async def _source_provenance(
    person_id: str,
    resume_fingerprint: str | None,
) -> dict | None:
    """How much of this profile is backed by verified resume evidence.

    The ingest gate already measures this and stores it on the ResumeSource, but
    nothing read it back, so the page had no way to say how well grounded a
    profile is. Returns None when no resume has been ingested - an absent
    measure must not render as a zero score.
    """
    if not resume_fingerprint:
        return None
    rows = await run_query(
        """
        MATCH (p:Person {id: $pid})-[:HAS_RESUME_SOURCE]->(s:ResumeSource)
        WHERE s.content_sha256 = $fingerprint
        RETURN s.validation_json AS validation_json
        """,
        {"pid": person_id, "fingerprint": resume_fingerprint},
    )
    if not rows:
        return None
    try:
        validation = json.loads(str(rows[0].get("validation_json") or ""))
    except (TypeError, ValueError):
        return None
    correlation = validation.get("correlation")
    if not isinstance(correlation, dict):
        return None

    total = correlation.get("claims_total")
    supported = correlation.get("claims_supported")
    if not isinstance(total, int) or not isinstance(supported, int) or total <= 0:
        return None
    completeness = correlation.get("completeness")
    completeness = completeness if isinstance(completeness, dict) else {}
    return {
        "claims_total": total,
        "claims_supported": supported,
        # Rounded to a whole percent: the underlying counts are small, and a
        # decimal would imply precision the measure does not have.
        "supported_pct": round(supported * 100 / total),
        "quarantined_records": len(correlation.get("quarantined_records") or []),
        "source_token_coverage": completeness.get("source_token_coverage"),
        "source_unit_coverage": completeness.get("source_unit_coverage"),
    }


async def get_full_profile(person_id: str) -> dict:
    """Read every Career DNA node for a person and return structured profile."""

    snapshot = await _active_person_snapshot(person_id)
    current_resume_fingerprint = snapshot.get("current_resume_fingerprint")

    # Every read below is keyed on this one person and none of them consumes
    # another's result, so running them in sequence made a profile load cost
    # eighteen round trips to Aura instead of one. They are issued together
    # now; run_query takes its own session per call, so the driver pool hands
    # each of them a connection.
    _specs = (
        ("roles", """
        MATCH (p:Person {id: $pid})-[hr:HELD_ROLE]->(r:Role)
        OPTIONAL MATCH (r)-[at:AT_EMPLOYER]->(e:Employer)
        WITH r, hr, head(collect(e)) AS e, head(collect(at)) AS at
        WITH r, hr, properties(r) AS rp,
             CASE WHEN e IS NULL THEN {} ELSE properties(e) END AS ep,
             CASE WHEN at IS NULL THEN {} ELSE properties(at) END AS atp
        RETURN coalesce(toString(rp['id']), elementId(r)) AS id,
               coalesce(rp['title'], rp['title_canonical'], rp['title_raw']) AS title,
               coalesce(rp['title_canonical'], rp['title'], rp['title_raw']) AS title_canonical,
               coalesce(rp['title_raw'], rp['title'], rp['title_canonical']) AS title_raw,
               coalesce(rp['title_canonical'], rp['title'], rp['title_raw']) AS canonical,
               coalesce(rp['company'], ep['name_canonical'], ep['name_raw'], ep['name']) AS company,
               coalesce(ep['name_canonical'], ep['name_raw'], ep['name'], rp['company']) AS employer,
               coalesce(atp['raw_name'], ep['name_raw']) AS employer_raw,
               ep['name_canonical'] AS employer_canonical,
               coalesce(rp['seniority'], rp['seniority_band']) AS seniority,
               coalesce(rp['function'], rp['function_canonical']) AS function,
               toString(rp['start_date']) AS start_date,
               toString(rp['end_date']) AS end_date,
               rp['start_date_raw'] AS start_date_raw,
               rp['end_date_raw'] AS end_date_raw,
               rp['is_current'] AS is_current,
               rp['employment_type'] AS employment_type,
               coalesce(rp['entry_kind'], 'employment') AS entry_kind,
               rp['entry_kind'] IS NULL AS entry_kind_inferred,
               rp['location_raw'] AS location_raw,
               rp['title_confidence'] AS title_confidence,
               atp['confidence'] AS employer_confidence,
               coalesce(rp['source'], atp['source'], hr.source) AS source,
               rp['resume_fingerprint'] AS resume_fingerprint,
               rp['description'] AS description,
               hr.sequence AS sequence
        ORDER BY CASE WHEN hr.sequence IS NULL THEN 1 ELSE 0 END,
                 hr.sequence ASC,
                 rp['start_date'] DESC
    """, {"pid": person_id}),
        ("skills", """
        MATCH (p:Person {id: $pid})-[hs:HAS_SKILL]->(s:Skill)
        WITH s, properties(s) AS sp, properties(hs) AS hp
        RETURN coalesce(sp['id'], sp['canonical_id'], elementId(s)) AS id,
               coalesce(sp['taxonomy_id'], sp['canonical_id']) AS canonical_id,
               coalesce(sp['taxonomy_mapped'], sp['canonical_id'] IS NOT NULL)
                 AS taxonomy_mapped,
               coalesce(sp['name'], sp['display_name']) AS name,
               coalesce(sp['display_name'], sp['name']) AS display_name,
               sp['category'] AS category,
               hp['confidence'] AS confidence,
               hp['source'] AS source,
               hp['skill_raw'] AS skill_raw,
               hp['proficiency'] AS proficiency,
               coalesce(hp['years'], hp['years_of_use']) AS years,
               hp['canonical_conf'] AS canonical_confidence,
               hp['extraction_canonical_confidence'] AS extraction_canonical_confidence,
               hp['is_primary'] AS is_primary,
               hp['resume_fingerprint'] AS resume_fingerprint,
               hp['context_snippets_json'] AS context_snippets_json
        ORDER BY hp['is_primary'] DESC, hp['confidence'] DESC, name ASC
    """, {"pid": person_id}),
        ("degree_education", """
        MATCH (p:Person {id: $pid})-[:EARNED_DEGREE]->(d:Degree)
        OPTIONAL MATCH (d)-[:FROM_INSTITUTION]->(i:Institution)
        WITH d, properties(d) AS dp,
             CASE WHEN i IS NULL THEN {} ELSE properties(i) END AS ip
        RETURN coalesce(toString(dp['id']), elementId(d)) AS id,
               coalesce(ip['name'], ip['name_canonical'], ip['name_raw'], dp['institution']) AS institution,
               coalesce(dp['institution_raw'], ip['name_raw']) AS institution_raw,
               coalesce(dp['institution_canonical'], ip['name_canonical']) AS institution_canonical,
               coalesce(dp['degree'], dp['degree_name'], dp['degree_type']) AS degree,
               dp['degree_type'] AS degree_type,
               dp['field'] AS field,
               toString(dp['start_year']) AS start_year,
               toString(dp['end_year']) AS end_year,
               toString(coalesce(dp['end_year'], dp['graduation_year'], dp['year'])) AS year,
               dp['gpa'] AS gpa,
               dp['honors'] AS honors,
               dp['source'] AS source,
               dp['resume_fingerprint'] AS resume_fingerprint
        ORDER BY year DESC, institution ASC
    """, {"pid": person_id}),
        ("legacy_education", """
        MATCH (p:Person {id: $pid})-[:HAS_EDUCATION]->(e:Education)
        WITH e, properties(e) AS ep
        RETURN coalesce(toString(ep['id']), elementId(e)) AS id,
               ep['institution'] AS institution,
               ep['institution_raw'] AS institution_raw,
               ep['institution_canonical'] AS institution_canonical,
               ep['degree'] AS degree,
               ep['degree_type'] AS degree_type,
               ep['field'] AS field,
               toString(ep['start_year']) AS start_year,
               toString(coalesce(ep['end_year'], ep['graduation_year'], ep['year'])) AS end_year,
               toString(coalesce(ep['graduation_year'], ep['end_year'], ep['year'])) AS year,
               ep['gpa'] AS gpa,
               ep['honors'] AS honors,
               ep['source'] AS source,
               ep['resume_fingerprint'] AS resume_fingerprint
        ORDER BY year DESC, institution ASC
    """, {"pid": person_id}),
        ("role_achievements", """
        MATCH (p:Person {id: $pid})-[hr:HELD_ROLE]->(r:Role)-[:HAS_ACHIEVEMENT]->(a:Achievement)
        WITH r, a, properties(r) AS rp, properties(a) AS ap
        RETURN ap['description'] AS description,
               ap['metric_type'] AS metric_type,
               ap['metric_value'] AS metric_value,
               ap['metric_unit'] AS metric_unit,
               ap['context'] AS context,
               CASE
                 WHEN ap['metric'] IS NOT NULL THEN ap['metric']
                 WHEN ap['metric_value'] IS NOT NULL AND ap['metric_unit'] IS NOT NULL
                   THEN CASE
                     WHEN trim(toString(ap['metric_unit'])) = '%' THEN toString(ap['metric_value']) + '%'
                     ELSE toString(ap['metric_value']) + ' ' + toString(ap['metric_unit'])
                   END
                 WHEN ap['metric_value'] IS NOT NULL THEN toString(ap['metric_value'])
                 ELSE NULL
               END AS metric,
               ap['impact'] AS impact,
               ap['confidence'] AS confidence,
               ap['in_role_sequence'] AS in_role_sequence,
               ap['source'] AS source,
               ap['resume_fingerprint'] AS resume_fingerprint,
               coalesce(ap['status'], ap['verification_status']) AS status,
               coalesce(toString(rp['id']), elementId(r)) AS role_id,
               coalesce(rp['title_canonical'], rp['title'], rp['title_raw']) AS role_title
        ORDER BY confidence DESC, role_title ASC
    """, {"pid": person_id}),
        ("legacy_achievements", """
        MATCH (p:Person {id: $pid})-[:HAS_ACHIEVEMENT]->(a:Achievement)
        WITH properties(a) AS ap
        RETURN ap['description'] AS description,
               ap['metric_type'] AS metric_type,
               ap['metric_value'] AS metric_value,
               ap['metric_unit'] AS metric_unit,
               ap['context'] AS context,
               CASE
                 WHEN ap['metric'] IS NOT NULL THEN ap['metric']
                 WHEN ap['metric_value'] IS NOT NULL AND ap['metric_unit'] IS NOT NULL
                   THEN CASE
                     WHEN trim(toString(ap['metric_unit'])) = '%' THEN toString(ap['metric_value']) + '%'
                     ELSE toString(ap['metric_value']) + ' ' + toString(ap['metric_unit'])
                   END
                 WHEN ap['metric_value'] IS NOT NULL THEN toString(ap['metric_value'])
                 ELSE NULL
               END AS metric,
               ap['impact'] AS impact,
               ap['confidence'] AS confidence,
               ap['in_role_sequence'] AS in_role_sequence,
               ap['source'] AS source,
               ap['resume_fingerprint'] AS resume_fingerprint,
               coalesce(ap['status'], ap['verification_status']) AS status,
               NULL AS role_id,
               NULL AS role_title
        ORDER BY confidence DESC, description ASC
    """, {"pid": person_id}),
        ("goals", """
        MATCH (p:Person {id: $pid})-[rel]->(g)
        WHERE type(rel) IN ['HAS_GOAL', 'ASPIRES_TO']
        WITH properties(g) AS gp
        WHERE coalesce(gp['source'], '') <> 'discovery_chat'
           OR (
             gp['profile_eligible'] = true
             AND gp['assertion_status'] = 'grounded_ai_extracted'
             AND size(coalesce(gp['source_interaction_ids'], [])) > 0
             AND trim(coalesce(gp['evidence_json'], '')) <> ''
           )
        RETURN gp['description'] AS description, gp['target_role'] AS target_role,
               gp['direction_status'] AS direction_status,
               gp['next_move'] AS next_move,
               gp['timeline_years'] AS timeline_years,
               gp['target_timeline_months'] AS target_timeline_months,
               gp['target_industries'] AS target_industries,
               gp['target_companies'] AS target_companies,
               gp['target_locations'] AS target_locations,
               gp['salary_floor_inr'] AS salary_floor_inr,
               gp['salary_floor_usd'] AS salary_floor_usd,
               gp['priority'] AS priority,
               gp['source'] AS source,
               gp['session_id'] AS session_id,
               gp['assertion_status'] AS assertion_status,
               gp['source_interaction_ids'] AS source_interaction_ids,
               gp['evidence_json'] AS evidence_json,
               gp['confidence'] AS confidence
        ORDER BY priority ASC
    """, {"pid": person_id}),
        ("motivators", """
        MATCH (p:Person {id: $pid})-[rel]->(m)
        WHERE type(rel) IN ['MOTIVATED_BY', 'HAS_MOTIVATOR']
        WITH properties(m) AS mp
        WHERE coalesce(mp['source'], '') <> 'discovery_chat'
           OR (
             mp['profile_eligible'] = true
             AND mp['assertion_status'] = 'grounded_ai_extracted'
             AND size(coalesce(mp['source_interaction_ids'], [])) > 0
             AND trim(coalesce(mp['evidence_json'], '')) <> ''
           )
        RETURN mp['type'] AS type, mp['description'] AS description,
               mp['strength'] AS strength,
               mp['primary_drivers'] AS primary_drivers,
               mp['drains'] AS drains,
               mp['mission_driven'] AS mission_driven,
               mp['growth_vs_stability'] AS growth_vs_stability,
               mp['source'] AS source,
               mp['session_id'] AS session_id,
               mp['assertion_status'] AS assertion_status,
               mp['source_interaction_ids'] AS source_interaction_ids,
               mp['evidence_json'] AS evidence_json,
               mp['confidence'] AS confidence
        ORDER BY strength DESC
    """, {"pid": person_id}),
        ("work_style", """
        MATCH (p:Person {id: $pid})-[rel]->(ws)
        WHERE type(rel) IN ['HAS_WORK_STYLE', 'HAS_BEHAVIORAL_PROFILE']
        WITH properties(ws) AS wsp
        WHERE coalesce(wsp['source'], '') <> 'discovery_chat'
           OR (
             wsp['profile_eligible'] = true
             AND wsp['assertion_status'] = 'grounded_ai_extracted'
             AND size(coalesce(wsp['source_interaction_ids'], [])) > 0
             AND trim(coalesce(wsp['evidence_json'], '')) <> ''
           )
        RETURN wsp['dimension'] AS dimension, wsp['value'] AS value,
               wsp['description'] AS description,
               wsp['collaboration'] AS collaboration,
               wsp['structure'] AS structure,
               wsp['pace'] AS pace,
               wsp['leadership_appetite'] AS leadership_appetite,
               wsp['work_setups'] AS work_setups,
               wsp['remote_preference'] AS remote_preference,
               wsp['risk_tolerance'] AS risk_tolerance,
               wsp['source'] AS source,
               wsp['session_id'] AS session_id,
               wsp['assertion_status'] AS assertion_status,
               wsp['source_interaction_ids'] AS source_interaction_ids,
               wsp['evidence_json'] AS evidence_json,
               wsp['confidence'] AS confidence
    """, {"pid": person_id}),
        ("constraints", """
        MATCH (p:Person {id: $pid})-[rel]->(c)
        WHERE type(rel) IN ['HAS_CONSTRAINT', 'CONSTRAINED_BY']
        WITH properties(c) AS cp
        WHERE coalesce(cp['source'], '') <> 'discovery_chat'
           OR (
             cp['profile_eligible'] = true
             AND cp['assertion_status'] = 'grounded_ai_extracted'
             AND size(coalesce(cp['source_interaction_ids'], [])) > 0
             AND trim(coalesce(cp['evidence_json'], '')) <> ''
           )
        RETURN cp['type'] AS type, cp['description'] AS description,
               cp['is_hard'] AS is_hard,
               cp['location_locked'] AS location_locked,
               cp['locations'] AS locations,
               cp['open_to_relocation'] AS open_to_relocation,
               cp['notice_period_days'] AS notice_period_days,
               cp['industry_exclusions'] AS industry_exclusions,
               cp['source'] AS source,
               cp['session_id'] AS session_id,
               cp['assertion_status'] AS assertion_status,
               cp['source_interaction_ids'] AS source_interaction_ids,
               cp['evidence_json'] AS evidence_json,
               cp['confidence'] AS confidence
    """, {"pid": person_id}),
        ("hidden_strengths", """
        MATCH (p:Person {id: $pid})-[rel]->(hs)
        WHERE type(rel) = 'HAS_HIDDEN_STRENGTH'
        WITH properties(hs) AS hsp
        WHERE coalesce(hsp['source'], '') <> 'discovery_chat'
           OR (
             hsp['profile_eligible'] = true
             AND hsp['assertion_status'] = 'grounded_ai_extracted'
             AND size(coalesce(hsp['source_interaction_ids'], [])) > 0
             AND trim(coalesce(hsp['evidence_json'], '')) <> ''
           )
        RETURN hsp['description'] AS description, hsp['evidence'] AS evidence,
               hsp['source'] AS source, hsp['session_id'] AS session_id,
               hsp['assertion_status'] AS assertion_status,
               hsp['source_interaction_ids'] AS source_interaction_ids,
               hsp['evidence_json'] AS evidence_json,
               hsp['confidence'] AS confidence
    """, {"pid": person_id}),
        ("defining_stories", """
        MATCH (p:Person {id: $pid})-[rel]->(ds)
        WHERE type(rel) = 'HAS_DEFINING_STORY'
        WITH properties(ds) AS dsp
        WHERE coalesce(dsp['source'], '') <> 'discovery_chat'
           OR (
             dsp['profile_eligible'] = true
             AND dsp['assertion_status'] = 'grounded_ai_extracted'
             AND size(coalesce(dsp['source_interaction_ids'], [])) > 0
             AND trim(coalesce(dsp['evidence_json'], '')) <> ''
           )
        RETURN dsp['story'] AS story, dsp['lesson'] AS lesson, dsp['era'] AS era,
               dsp['source'] AS source, dsp['session_id'] AS session_id,
               dsp['assertion_status'] AS assertion_status,
               dsp['source_interaction_ids'] AS source_interaction_ids,
               dsp['evidence_json'] AS evidence_json,
               dsp['confidence'] AS confidence
    """, {"pid": person_id}),
        ("platforms", """
        MATCH (p:Person {id: $pid})-[rel]->(pc)
        WHERE type(rel) = 'CONNECTED_TO'
        WITH properties(pc) AS pcp
        RETURN pcp['platform'] AS platform, pcp['username'] AS username,
               pcp['verified'] AS verified, pcp['confidence'] AS confidence,
               toString(pcp['connected_at']) AS connected_at
    """, {"pid": person_id}),
        ("proof", """
        MATCH (p:Person {id: $pid})-[rel]->(pw)
        WHERE type(rel) IN ['HAS_PROOF', 'HAS_PROOF_OF_WORK']
        WITH properties(pw) AS pwp
        RETURN pwp['platform'] AS platform, pwp['title'] AS title, pwp['url'] AS url,
               pwp['description'] AS description, pwp['stars'] AS stars,
               pwp['language'] AS language, pwp['confidence'] AS confidence,
               pwp['verified'] AS verified
        ORDER BY stars DESC
    """, {"pid": person_id}),
        ("certifications", """
        MATCH (p:Person {id: $pid})-[hc:HAS_CERTIFICATION]->(c:Certification)
        RETURN coalesce(toString(c.id), c.name + '|' + coalesce(c.issuer, '')) AS id,
               c.name AS name,
               c.issuer AS issuer,
               hc.year AS year,
               coalesce(hc.source, c.source) AS source,
               hc.resume_fingerprint AS resume_fingerprint
        ORDER BY hc.year DESC, c.name ASC
    """, {"pid": person_id}),
        ("additional_evidence_rows", """
        MATCH (p:Person {id: $pid})-[:HAS_ADDITIONAL_EVIDENCE]->(ae:AdditionalEvidence)
        WITH ae, properties(ae) AS ap
        WHERE coalesce(ap['profile_eligible'], true) = true
          AND NOT coalesce(ap['source'], '') IN ['discovery_chat', 'discovery_onboarding']
        RETURN coalesce(ap['id'], elementId(ae)) AS id,
               ap['category'] AS category,
               ap['reason'] AS reason,
               ap['source'] AS source,
               ap['text'] AS text,
               ap['data_json'] AS data_json,
               ap['data_hash'] AS data_hash,
               ap['source_interaction_id'] AS source_interaction_id,
               ap['assertion_status'] AS assertion_status,
               ap['profile_eligible'] AS profile_eligible,
               ap['resume_eligible'] AS resume_eligible,
               ap['resume_fingerprint'] AS resume_fingerprint,
               toString(ap['created_at']) AS created_at
        ORDER BY created_at DESC
    """, {"pid": person_id}),
        ("career_stage_rows", """
        MATCH (p:Person {id: $pid})-[:IN_CAREER_STAGE]->(cs:CareerStage)
        RETURN cs.stage AS stage, cs.source AS source
    """, {"pid": person_id}),
        ("salary_rows", """
        MATCH (p:Person {id: $pid})-[:HAS_SALARY_EXPECTATION]->(se:SalaryExpectation)
        RETURN se.target_lpa AS target_lpa, se.current_lpa AS current_lpa,
               se.currency AS currency, se.source AS source
    """, {"pid": person_id}),
        ("compensation_rows", """
        MATCH (p:Person {id: $pid})-[:HAS_COMPENSATION]->(c:Compensation)
        WITH properties(c) AS cp
        WHERE cp['profile_eligible'] = true
          AND cp['assertion_status'] = 'grounded_ai_extracted'
          AND size(coalesce(cp['source_interaction_ids'], [])) > 0
          AND trim(coalesce(cp['evidence_json'], '')) <> ''
        RETURN cp['current_lpa'] AS current_lpa,
               cp['current_role_start_lpa'] AS current_role_start_lpa,
               cp['source'] AS source
    """, {"pid": person_id}),
    )
    _rows = dict(
        zip(
            (name for name, _cypher, _params in _specs),
            await asyncio.gather(
                *(run_query(cypher, params) for _name, cypher, params in _specs)
            ),
        )
    )


    # ── Roles ──────────────────────────────────────────────────────────────────
    roles = _rows["roles"]
    roles = _filter_current_resume_rows(roles, current_resume_fingerprint)
    grouped_positions, standalone_projects = positions_payload(roles)

    # ── Skills ─────────────────────────────────────────────────────────────────
    skills = _rows["skills"]
    skills = _filter_current_resume_rows(skills, current_resume_fingerprint)
    skills = [_normalize_skill_row(skill) for skill in skills]

    # ── Education ──────────────────────────────────────────────────────────────
    degree_education = _rows["degree_education"]
    degree_education = _filter_current_resume_rows(
        degree_education, current_resume_fingerprint
    )
    legacy_education = _rows["legacy_education"]
    legacy_education = _filter_current_resume_rows(
        legacy_education, current_resume_fingerprint
    )
    education = _merge_education_rows(degree_education + legacy_education)

    # ── Achievements ───────────────────────────────────────────────────────────
    role_achievements = _rows["role_achievements"]
    role_achievements = _filter_current_resume_rows(
        role_achievements, current_resume_fingerprint
    )
    legacy_achievements = _rows["legacy_achievements"]
    legacy_achievements = _filter_current_resume_rows(
        legacy_achievements, current_resume_fingerprint
    )
    achievements = [
        _normalize_achievement_row(a)
        for a in _merge_achievement_rows(role_achievements, legacy_achievements)
    ]

    # ── Goals / Aspirations ─────────────────────────────────────────────────────
    goals = _rows["goals"]
    # ── Motivators ─────────────────────────────────────────────────────────────
    motivators = _rows["motivators"]
    # ── Work Style / Behavioral Profile ─────────────────────────────────────────
    work_style = _rows["work_style"]

    # ── Constraints / Personal Constraints ────────────────────────────────────
    constraints = _rows["constraints"]

    # ── Hidden Strengths ───────────────────────────────────────────────────────
    hidden_strengths = _rows["hidden_strengths"]

    # ── Defining Stories ───────────────────────────────────────────────────────
    defining_stories = _rows["defining_stories"]

    # ── Platform Connections ───────────────────────────────────────────────────
    platforms = _rows["platforms"]

    # ── Proof of Work ──────────────────────────────────────────────────────────
    proof = _rows["proof"]

    # ── Certifications ─────────────────────────────────────────────────────────
    certifications = _rows["certifications"]
    certifications = _filter_current_resume_rows(
        certifications, current_resume_fingerprint
    )

    # ── Additional / Misc Evidence ─────────────────────────────────────────────
    additional_evidence_rows = _rows["additional_evidence_rows"]
    additional_evidence_rows = _filter_current_resume_rows(
        additional_evidence_rows, current_resume_fingerprint
    )
    additional_evidence = [
        _normalize_additional_evidence_row(row)
        for row in additional_evidence_rows
        if row.get("profile_eligible") is not False
    ]

    # ── Career Stage (Phase 1) ────────────────────────────────────────────────
    career_stage_rows = _rows["career_stage_rows"]
    career_stage = career_stage_rows[0]["stage"] if career_stage_rows else None

    # ── Salary Expectation (Phase 1) ──────────────────────────────────────────
    salary_expectation = _salary_expectation(
        _rows["salary_rows"], _rows["compensation_rows"],
    )

    # ── DNA score summary ──────────────────────────────────────────────────────
    total_nodes = (
        len(roles) + len(skills) + len(education) + len(achievements) +
        len(goals) + len(motivators) + len(proof) + len(platforms) +
        len(certifications) + len(additional_evidence)
    )
    completeness = min(100, round(total_nodes / 30 * 100))  # ~30 nodes = 100%

    profile = {
        "person_id": person_id,
        "identity": _identity_from_snapshot(snapshot),
        "current_resume_fingerprint": current_resume_fingerprint,
        # Real version identity: how many resumes this person has committed.
        # The design comp showed "Version 2.4", which nothing produces.
        "resume_version": snapshot.get("resume_version"),
        "resume_updated_at": snapshot.get("resume_updated_at"),
        "completeness_pct": completeness,
        "source_provenance": await _source_provenance(
            person_id, current_resume_fingerprint
        ),
        "career_stage": career_stage,
        "salary_expectation": salary_expectation,
        "roles": roles,
        "skills": skills,
        "education": education,
        "achievements": achievements,
        "certifications": certifications,
        "goals": goals,
        "motivators": motivators,
        "work_style": work_style,
        "constraints": constraints,
        "hidden_strengths": hidden_strengths,
        "defining_stories": defining_stories,
        "platforms": platforms,
        "proof_of_work": proof,
        "positions": grouped_positions,
        "standalone_projects": standalone_projects,
        "summary": {
            "total_roles": len(grouped_positions),
            "total_positions": len(grouped_positions),
            "total_projects": sum(
                len(position.get("engagements") or [])
                for position in grouped_positions
            ) + len(standalone_projects),
            "total_work_entries": len(roles),
            "total_skills": len(skills),
            "current_role": current_position(roles),
            "top_skills": [
                s.get("name") or s.get("display_name")
                for s in skills[:8]
                if s.get("name") or s.get("display_name")
            ],
            "has_goals": len(goals) > 0,
            "proof_count": len(proof),
        },
    }

    profile["additional_evidence"] = additional_evidence

    # Deletion may race a multi-query profile read. Never release the assembled
    # profile unless the identity is still active at response time.
    await _active_person_snapshot(person_id)
    return profile


async def get_career_narrative(person_id: str, *, lossless: bool = True) -> str:
    """Career DNA context for downstream AI.

    Two consumers want opposite things from this. Validation and the analysis
    agents want every field, so the default appends the whole profile as JSON
    and nothing is lost. A coach wants to read it: on a real profile that dump
    was 26,000 of 30,000 characters - hashes, ids, timestamps, and the person's
    phone number four times over - leaving the career story a rounding error in
    its own context window. Asked to open by naming someone's current role, the
    model was working from a few hundred tokens of prose buried under several
    thousand of machine metadata, and asked the generic questions you would
    expect of something that could not find the specifics.

    So ``lossless=False`` returns the prose only. It drops nothing a reader
    needs: every category above is already rendered in it, in sentences. The
    default is unchanged, because the voice service and the analysis agents
    read this endpoint too and neither asked for a new shape.
    """
    profile = await get_full_profile(person_id)
    lines = []
    current = profile["summary"].get("current_role")
    if current:
        current_label = _role_label(current)
        if current_label:
            lines.append(f"Current: {current_label}")
    if profile["roles"]:
        current_id = current.get("id") if current else None
        past = [
            role
            for role in positions(profile["roles"])
            if (
                role.get("id") != current_id
                if current_id is not None
                else role != current
            )
        ]
        past_labels = [label for label in map(_role_label, past) if label]
        if past_labels:
            lines.append("Past: " + ", ".join(past_labels))
        project_labels = [
            label for label in map(_role_label, projects(profile["roles"])) if label
        ]
        if project_labels:
            lines.append("Projects and engagements: " + ", ".join(project_labels))
    skill_names = [
        skill.get("name") or skill.get("display_name")
        for skill in profile["skills"]
        if skill.get("name") or skill.get("display_name")
    ]
    if skill_names:
        lines.append("Skills: " + ", ".join(skill_names))
    if profile["education"]:
        education_summaries = [
            summary
            for education in profile["education"]
            if (summary := _education_summary(education))
        ]
        if education_summaries:
            lines.append("Education: " + "; ".join(education_summaries))
    if profile["achievements"]:
        achievement_summaries = [
            summary
            for achievement in profile["achievements"]
            if (summary := _achievement_summary(achievement))
        ]
        if achievement_summaries:
            lines.append("Achievements: " + "; ".join(achievement_summaries))
    if profile.get("certifications"):
        certification_summaries = [
            summary
            for certification in profile["certifications"]
            if (summary := _certification_summary(certification))
        ]
        if certification_summaries:
            lines.append("Certifications: " + ", ".join(certification_summaries))
    if profile["goals"]:
        for goal_data in profile["goals"]:
            goal = goal_data.get("description") or goal_data.get("target_role") or "not specified"
            if goal_data.get("target_timeline_months") is not None:
                timeline = f"{goal_data['target_timeline_months']} months"
            else:
                timeline = f"{goal_data.get('timeline_years', '?')} years"
            goal_details = []
            for label, key in (
                ("industries", "target_industries"),
                ("companies", "target_companies"),
                ("locations", "target_locations"),
                ("INR salary floor", "salary_floor_inr"),
                ("USD salary floor", "salary_floor_usd"),
            ):
                value = _display_profile_value(goal_data.get(key))
                if value:
                    goal_details.append(f"{label}: {value}")
            goal_line = f"Goal: {goal} in {timeline}"
            if goal_details:
                goal_line += "; " + "; ".join(goal_details)
            lines.append(goal_line)
    if profile["motivators"]:
        motivator_labels = []
        motivator_details = []
        for motivator in profile["motivators"]:
            drivers = motivator.get("primary_drivers") or []
            if isinstance(drivers, list):
                motivator_labels.extend(str(driver) for driver in drivers if driver)
            elif drivers:
                motivator_labels.append(str(drivers))
            elif motivator.get("type"):
                motivator_labels.append(str(motivator["type"]))
            for label, key in (
                ("drains", "drains"),
                ("orientation", "growth_vs_stability"),
                ("mission driven", "mission_driven"),
            ):
                value = _display_profile_value(motivator.get(key))
                if value:
                    motivator_details.append(f"{label}: {value}")
        if motivator_labels:
            motivator_line = "Motivators: " + ", ".join(motivator_labels)
            if motivator_details:
                motivator_line += "; " + "; ".join(motivator_details)
            lines.append(motivator_line)
    work_style_details = _profile_category_details(
        profile.get("work_style", []),
        (
            "dimension",
            "value",
            "description",
            "collaboration",
            "structure",
            "pace",
            "leadership_appetite",
            "work_setups",
            "remote_preference",
            "risk_tolerance",
        ),
    )
    if work_style_details:
        lines.append("Work style: " + "; ".join(work_style_details))
    constraint_details = _profile_category_details(
        profile.get("constraints", []),
        (
            "type",
            "description",
            "is_hard",
            "location_locked",
            "locations",
            "open_to_relocation",
            "notice_period_days",
            "industry_exclusions",
        ),
    )
    if constraint_details:
        lines.append("Constraints: " + "; ".join(constraint_details))
    hidden_strength_details = _profile_category_details(
        profile.get("hidden_strengths", []),
        ("description", "evidence", "source", "confidence"),
    )
    if hidden_strength_details:
        lines.append("Hidden strengths: " + "; ".join(hidden_strength_details))
    defining_story_details = _profile_category_details(
        profile.get("defining_stories", []),
        ("story", "lesson", "era", "source", "confidence"),
    )
    if defining_story_details:
        lines.append("Defining stories: " + "; ".join(defining_story_details))
    if profile.get("additional_evidence"):
        evidence_details = [
            _additional_evidence_summary(evidence)
            for evidence in profile["additional_evidence"]
        ]
        lines.append("Additional evidence: " + "; ".join(evidence_details))

    lossless_categories = {
        key: profile.get(key, [])
        for key in (
            "roles",
            "skills",
            "education",
            "achievements",
            "certifications",
            "goals",
            "motivators",
            "work_style",
            "constraints",
            "hidden_strengths",
            "defining_stories",
            "platforms",
            "proof_of_work",
            "additional_evidence",
        )
    }
    if lossless:
        lines.append(
            "Structured Career DNA: "
            + json.dumps(
                lossless_categories,
                ensure_ascii=False,
                default=str,
                separators=(",", ":"),
                sort_keys=True,
            )
        )
    return " | ".join(lines)


def _profile_category_details(rows: list[dict], keys: tuple[str, ...]) -> list[str]:
    details = []
    for row in rows:
        values = []
        for key in keys:
            value = _display_profile_value(row.get(key))
            if value:
                values.append(f"{key.replace('_', ' ')}: {value}")
        if values:
            details.append(", ".join(values))
    return details


def _display_profile_value(value: object) -> str:
    if value is None or value == "" or value == [] or value == {}:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (list, tuple, set)):
        return ", ".join(
            displayed
            for item in value
            if (displayed := _display_profile_value(item))
        )
    if isinstance(value, dict):
        return ", ".join(
            f"{key}: {displayed}"
            for key, item in value.items()
            if (displayed := _display_profile_value(item))
        )
    return str(value)


def _role_title(role: dict) -> str:
    return (
        role.get("title_canonical")
        or role.get("canonical")
        or role.get("title")
        or role.get("title_raw")
        or ""
    )


def _role_employer(role: dict) -> str:
    return role.get("employer") or role.get("company") or ""


def _role_label(role: dict) -> str:
    title = _role_title(role)
    employer = _role_employer(role)
    if title and employer:
        return f"{title} at {employer}"
    return title or employer


def _achievement_summary(achievement: dict) -> str:
    description = achievement.get("description") or ""
    metric_text = _normalize_metric_text(achievement.get("metric") or _format_metric(achievement))
    role_title = achievement.get("role_title") or ""

    parts = [description]
    if metric_text and metric_text not in description:
        parts.append(f"({metric_text})")
    if role_title:
        parts.append(f"for {role_title}")
    return " ".join(part for part in parts if part).strip()


def _normalize_achievement_row(achievement: dict) -> dict:
    normalized = dict(achievement)
    normalized["metric"] = _normalize_metric_text(
        normalized.get("metric") or _format_metric(normalized)
    )
    return normalized


def _normalize_skill_row(skill: dict) -> dict:
    normalized = dict(skill)
    context_json = normalized.pop("context_snippets_json", None)
    if context_json and "context_snippets" not in normalized:
        try:
            parsed = json.loads(context_json)
            normalized["context_snippets"] = parsed if isinstance(parsed, list) else [str(parsed)]
        except (TypeError, json.JSONDecodeError):
            normalized["context_snippets"] = [str(context_json)]
    return normalized


def _normalize_additional_evidence_row(row: dict) -> dict:
    normalized = dict(row)
    data_json = normalized.pop("data_json", None)
    if data_json and "data" not in normalized:
        try:
            normalized["data"] = json.loads(data_json)
        except (TypeError, json.JSONDecodeError):
            normalized["data"] = data_json
    return normalized


def _salary_expectation(
    salary_rows: list[dict],
    compensation_rows: list[dict],
) -> dict | None:
    """One pay record from the onboarding sliders and the discovery answers.

    Onboarding supplies the target and, optionally, current pay; discovery
    supplies what the person earns now and what they started on, quoted from
    their own words, so where both name the current figure the quoted one wins.
    """
    record = dict(salary_rows[0]) if salary_rows else {}
    quoted = compensation_rows[0] if compensation_rows else {}
    for key in ("current_lpa", "current_role_start_lpa"):
        if quoted.get(key) is not None:
            record[key] = quoted[key]
    return record or None


def _merge_achievement_rows(role_rows: list[dict], legacy_rows: list[dict]) -> list[dict]:
    merged = [dict(row) for row in role_rows]

    for legacy_row in legacy_rows:
        match = next(
            (
                row
                for row in merged
                if _achievement_claim_key(row) == _achievement_claim_key(legacy_row)
            ),
            None,
        )
        if match is None:
            merged.append(dict(legacy_row))
        else:
            _fill_missing_values(match, legacy_row)

    return merged


def _merge_education_rows(rows: list[dict]) -> list[dict]:
    merged_by_key = {}
    merged = []
    for row in rows:
        key = (
            _dedupe_value(row.get("institution")),
            _education_degree_key(row),
            _dedupe_value(row.get("field")),
            _dedupe_value(row.get("year") or row.get("end_year")),
        )
        if key in merged_by_key:
            _merge_profile_row(merged_by_key[key], row)
            continue
        merged_by_key[key] = dict(row)
        merged.append(merged_by_key[key])
    return merged


def _education_degree_key(row: dict) -> str:
    degree_type = _dedupe_value(row.get("degree_type"))
    if degree_type:
        return degree_type

    degree = _dedupe_value(row.get("degree"))
    compact = "".join(character for character in degree if character.isalnum())
    for family, prefixes in (
        ("bachelor", ("bachelor", "btech", "bsc", "beng", "be")),
        ("master", ("master", "mtech", "msc", "meng", "mba")),
        ("phd", ("phd", "doctor")),
        ("diploma", ("diploma",)),
        ("certificate", ("certificate", "certification")),
    ):
        if compact.startswith(prefixes):
            return family
    return degree


def _filter_current_resume_rows(
    rows: list[dict], current_resume_fingerprint: object
) -> list[dict]:
    if not current_resume_fingerprint:
        return rows
    resume_sources = {
        "resume",
        "resume_pipeline",
        "resume_upload",
        "cv",
        "cv_import",
        "legacy",
        "legacy_import",
    }
    current_rows = []
    for row in rows:
        if row.get("resume_fingerprint") == current_resume_fingerprint:
            current_rows.append(row)
            continue
        source = str(row.get("source") or "").strip().casefold()
        if row.get("resume_fingerprint") is None and source and source not in resume_sources:
            current_rows.append(row)
    return current_rows


def _achievement_claim_key(row: dict) -> tuple[str, ...]:
    return (
        _dedupe_value(row.get("description")),
        _normalize_metric_text(row.get("metric") or _format_metric(row)).lower(),
    )


def _merge_profile_row(base: dict, candidate: dict) -> dict:
    for key, value in candidate.items():
        if _is_missing(base.get(key)) and not _is_missing(value):
            base[key] = value
        elif key == "degree" and not _values_equal(base.get(key), value):
            _add_alias(base, "degree_aliases", value)
    return base


def _fill_missing_values(base: dict, candidate: dict) -> dict:
    for key, value in candidate.items():
        if _is_missing(base.get(key)) and not _is_missing(value):
            base[key] = value
    return base


def _add_alias(row: dict, key: str, value: object) -> None:
    if _is_missing(value):
        return
    aliases = row.setdefault(key, [])
    if str(value).strip() not in {str(alias).strip() for alias in aliases}:
        aliases.append(value)


def _values_equal(left: object, right: object) -> bool:
    return _dedupe_value(left) == _dedupe_value(right)


def _is_missing(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def _dedupe_value(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip().lower()


def _format_metric(achievement: dict) -> str:
    value = achievement.get("metric_value")
    unit = achievement.get("metric_unit")
    if value is None:
        return ""
    if unit:
        if str(unit).strip() == "%":
            return f"{value}%"
        return f"{value} {unit}"
    return str(value)


def _normalize_metric_text(metric: object) -> str:
    if metric is None:
        return ""
    return str(metric).replace(" %", "%").strip()


def _education_summary(education: dict) -> str:
    degree = education.get("degree") or education.get("degree_type") or ""
    field = education.get("field") or ""
    institution = education.get("institution") or ""
    start_year = education.get("start_year")
    end_year = education.get("end_year") or education.get("year")
    qualification = " in ".join(part for part in (str(degree), str(field)) if part)
    summary = qualification
    if institution:
        summary += f" from {institution}" if summary else str(institution)
    if start_year or end_year:
        summary += f" ({start_year or '?'}-{end_year or '?'})"
    details = []
    if education.get("gpa") is not None:
        details.append(f"GPA {education['gpa']}")
    if education.get("honors"):
        details.append(str(education["honors"]))
    if details:
        summary += ", " + ", ".join(details)
    return summary


def _additional_evidence_summary(evidence: dict) -> str:
    heading = ": ".join(
        str(value)
        for value in (evidence.get("category"), evidence.get("reason"))
        if value
    )
    details = []
    if evidence.get("text"):
        details.append(str(evidence["text"]))
    if evidence.get("data") not in (None, "", [], {}):
        details.append(
            json.dumps(
                evidence["data"],
                ensure_ascii=False,
                default=str,
                separators=(",", ":"),
                sort_keys=True,
            )
        )
    if heading and details:
        return f"{heading} - {'; '.join(details)}"
    return heading or "; ".join(details)


def _certification_summary(certification: dict) -> str:
    name = certification.get("name") or certification.get("title") or ""
    issuer = certification.get("issuer") or ""
    year = certification.get("year")

    if name and issuer and year:
        return f"{name} by {issuer} ({year})"
    if name and issuer:
        return f"{name} by {issuer}"
    if name and year:
        return f"{name} ({year})"
    return name
