from __future__ import annotations

"""
Career DNA full profile read — surfaces all graph data for a person.
Used by the candidate profile dashboard.
"""

import json

from ..neo4j_client import run_query


async def get_full_profile(person_id: str) -> dict:
    """Read every Career DNA node for a person and return structured profile."""

    # ── Roles ──────────────────────────────────────────────────────────────────
    roles = await run_query("""
        MATCH (p:Person {id: $pid})-[hr:HELD_ROLE]->(r:Role)
        OPTIONAL MATCH (r)-[:AT_EMPLOYER]->(e:Employer)
        WITH r, hr, head(collect(e)) AS e
        WITH r, hr, properties(r) AS rp,
             CASE WHEN e IS NULL THEN {} ELSE properties(e) END AS ep
        RETURN coalesce(toString(rp['id']), elementId(r)) AS id,
               coalesce(rp['title'], rp['title_canonical'], rp['title_raw']) AS title,
               coalesce(rp['title_canonical'], rp['title'], rp['title_raw']) AS title_canonical,
               coalesce(rp['title_raw'], rp['title'], rp['title_canonical']) AS title_raw,
               coalesce(rp['title_canonical'], rp['title'], rp['title_raw']) AS canonical,
               coalesce(rp['company'], ep['name_canonical'], ep['name_raw'], ep['name']) AS company,
               coalesce(ep['name_canonical'], ep['name_raw'], ep['name'], rp['company']) AS employer,
               coalesce(rp['seniority'], rp['seniority_band']) AS seniority,
               coalesce(rp['function'], rp['function_canonical']) AS function,
               toString(rp['start_date']) AS start_date,
               toString(rp['end_date']) AS end_date,
               rp['is_current'] AS is_current,
               rp['description'] AS description,
               hr.sequence AS sequence
        ORDER BY CASE WHEN hr.sequence IS NULL THEN 1 ELSE 0 END,
                 hr.sequence ASC,
                 rp['start_date'] DESC
    """, {"pid": person_id})

    # ── Skills ─────────────────────────────────────────────────────────────────
    skills = await run_query("""
        MATCH (p:Person {id: $pid})-[hs:HAS_SKILL]->(s:Skill)
        WITH s, properties(s) AS sp, properties(hs) AS hp
        RETURN coalesce(sp['canonical_id'], sp['id'], elementId(s)) AS id,
               coalesce(sp['name'], sp['display_name']) AS name,
               coalesce(sp['display_name'], sp['name']) AS display_name,
               sp['category'] AS category,
               hp['confidence'] AS confidence,
               hp['source'] AS source,
               hp['proficiency'] AS proficiency,
               coalesce(hp['years'], hp['years_of_use']) AS years,
               hp['is_primary'] AS is_primary,
               hp['context_snippets_json'] AS context_snippets_json
        ORDER BY hp['is_primary'] DESC, hp['confidence'] DESC, name ASC
    """, {"pid": person_id})
    skills = [_normalize_skill_row(skill) for skill in skills]

    # ── Education ──────────────────────────────────────────────────────────────
    degree_education = await run_query("""
        MATCH (p:Person {id: $pid})-[:EARNED_DEGREE]->(d:Degree)
        OPTIONAL MATCH (d)-[:FROM_INSTITUTION]->(i:Institution)
        WITH d, properties(d) AS dp,
             CASE WHEN i IS NULL THEN {} ELSE properties(i) END AS ip
        RETURN coalesce(ip['name'], ip['name_canonical'], ip['name_raw'], dp['institution']) AS institution,
               coalesce(dp['degree'], dp['degree_name'], dp['degree_type']) AS degree,
               dp['degree_type'] AS degree_type,
               dp['field'] AS field,
               toString(dp['start_year']) AS start_year,
               toString(dp['end_year']) AS end_year,
               toString(coalesce(dp['end_year'], dp['graduation_year'], dp['year'])) AS year,
               dp['gpa'] AS gpa,
               dp['honors'] AS honors
        ORDER BY year DESC, institution ASC
    """, {"pid": person_id})
    legacy_education = await run_query("""
        MATCH (p:Person {id: $pid})-[:HAS_EDUCATION]->(e:Education)
        WITH properties(e) AS ep
        RETURN ep['institution'] AS institution,
               ep['degree'] AS degree,
               ep['degree_type'] AS degree_type,
               ep['field'] AS field,
               toString(ep['start_year']) AS start_year,
               toString(coalesce(ep['end_year'], ep['graduation_year'], ep['year'])) AS end_year,
               toString(coalesce(ep['graduation_year'], ep['end_year'], ep['year'])) AS year,
               ep['gpa'] AS gpa,
               ep['honors'] AS honors
        ORDER BY year DESC, institution ASC
    """, {"pid": person_id})
    education = _merge_education_rows(degree_education + legacy_education)

    # ── Achievements ───────────────────────────────────────────────────────────
    role_achievements = await run_query("""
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
               coalesce(ap['status'], ap['verification_status']) AS status,
               coalesce(toString(rp['id']), elementId(r)) AS role_id,
               coalesce(rp['title_canonical'], rp['title'], rp['title_raw']) AS role_title
        ORDER BY confidence DESC, role_title ASC
    """, {"pid": person_id})
    legacy_achievements = await run_query("""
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
               coalesce(ap['status'], ap['verification_status']) AS status,
               NULL AS role_id,
               NULL AS role_title
        ORDER BY confidence DESC, description ASC
    """, {"pid": person_id})
    achievements = [
        _normalize_achievement_row(a)
        for a in _merge_achievement_rows(role_achievements, legacy_achievements)
    ]

    # ── Goals ──────────────────────────────────────────────────────────────────
    goals = await run_query("""
        MATCH (p:Person {id: $pid})-[rel]->(g)
        WHERE type(rel) = 'HAS_GOAL'
        WITH properties(g) AS gp
        RETURN gp['description'] AS description, gp['target_role'] AS target_role,
               gp['timeline_years'] AS timeline_years, gp['priority'] AS priority
        ORDER BY priority ASC
    """, {"pid": person_id})

    # ── Motivators ─────────────────────────────────────────────────────────────
    motivators = await run_query("""
        MATCH (p:Person {id: $pid})-[rel]->(m)
        WHERE type(rel) = 'MOTIVATED_BY'
        WITH properties(m) AS mp
        RETURN mp['type'] AS type, mp['description'] AS description, mp['strength'] AS strength
        ORDER BY strength DESC
    """, {"pid": person_id})

    # ── Work Style ─────────────────────────────────────────────────────────────
    work_style = await run_query("""
        MATCH (p:Person {id: $pid})-[rel]->(ws)
        WHERE type(rel) = 'HAS_WORK_STYLE'
        WITH properties(ws) AS wsp
        RETURN wsp['dimension'] AS dimension, wsp['value'] AS value, wsp['description'] AS description
    """, {"pid": person_id})

    # ── Constraints ────────────────────────────────────────────────────────────
    constraints = await run_query("""
        MATCH (p:Person {id: $pid})-[rel]->(c)
        WHERE type(rel) = 'HAS_CONSTRAINT'
        WITH properties(c) AS cp
        RETURN cp['type'] AS type, cp['description'] AS description, cp['is_hard'] AS is_hard
    """, {"pid": person_id})

    # ── Hidden Strengths ───────────────────────────────────────────────────────
    hidden_strengths = await run_query("""
        MATCH (p:Person {id: $pid})-[rel]->(hs)
        WHERE type(rel) = 'HAS_HIDDEN_STRENGTH'
        WITH properties(hs) AS hsp
        RETURN hsp['description'] AS description, hsp['evidence'] AS evidence
    """, {"pid": person_id})

    # ── Defining Stories ───────────────────────────────────────────────────────
    defining_stories = await run_query("""
        MATCH (p:Person {id: $pid})-[rel]->(ds)
        WHERE type(rel) = 'HAS_DEFINING_STORY'
        WITH properties(ds) AS dsp
        RETURN dsp['story'] AS story, dsp['lesson'] AS lesson, dsp['era'] AS era
    """, {"pid": person_id})

    # ── Platform Connections ───────────────────────────────────────────────────
    platforms = await run_query("""
        MATCH (p:Person {id: $pid})-[rel]->(pc)
        WHERE type(rel) = 'CONNECTED_TO'
        WITH properties(pc) AS pcp
        RETURN pcp['platform'] AS platform, pcp['username'] AS username,
               pcp['verified'] AS verified, pcp['confidence'] AS confidence,
               toString(pcp['connected_at']) AS connected_at
    """, {"pid": person_id})

    # ── Proof of Work ──────────────────────────────────────────────────────────
    proof = await run_query("""
        MATCH (p:Person {id: $pid})-[rel]->(pw)
        WHERE type(rel) = 'HAS_PROOF'
        WITH properties(pw) AS pwp
        RETURN pwp['platform'] AS platform, pwp['title'] AS title, pwp['url'] AS url,
               pwp['description'] AS description, pwp['stars'] AS stars,
               pwp['language'] AS language, pwp['confidence'] AS confidence,
               pwp['verified'] AS verified
        ORDER BY stars DESC
        LIMIT 20
    """, {"pid": person_id})

    # ── Certifications ─────────────────────────────────────────────────────────
    certifications = await run_query("""
        MATCH (p:Person {id: $pid})-[hc:HAS_CERTIFICATION]->(c:Certification)
        RETURN coalesce(toString(c.id), c.name + '|' + coalesce(c.issuer, '')) AS id,
               c.name AS name,
               c.issuer AS issuer,
               hc.year AS year
        ORDER BY hc.year DESC, c.name ASC
    """, {"pid": person_id})

    # ── Additional / Misc Evidence ─────────────────────────────────────────────
    additional_evidence_rows = await run_query("""
        MATCH (p:Person {id: $pid})-[:HAS_ADDITIONAL_EVIDENCE]->(ae:AdditionalEvidence)
        WITH ae, properties(ae) AS ap
        RETURN coalesce(ap['id'], elementId(ae)) AS id,
               ap['category'] AS category,
               ap['reason'] AS reason,
               ap['source'] AS source,
               ap['text'] AS text,
               ap['data_json'] AS data_json,
               toString(ap['created_at']) AS created_at
        ORDER BY created_at DESC
    """, {"pid": person_id})
    additional_evidence = [
        _normalize_additional_evidence_row(row)
        for row in additional_evidence_rows
    ]

    # ── DNA score summary ──────────────────────────────────────────────────────
    total_nodes = (
        len(roles) + len(skills) + len(education) + len(achievements) +
        len(goals) + len(motivators) + len(proof) + len(platforms) +
        len(certifications) + len(additional_evidence)
    )
    completeness = min(100, round(total_nodes / 30 * 100))  # ~30 nodes = 100%

    profile = {
        "person_id": person_id,
        "completeness_pct": completeness,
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
        "summary": {
            "total_roles": len(roles),
            "total_skills": len(skills),
            "current_role": next((r for r in roles if r.get("is_current")), roles[0] if roles else None),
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

    return profile


async def get_career_narrative(person_id: str) -> str:
    """Generate a Career DNA summary string for use as LLM context."""
    profile = await get_full_profile(person_id)
    lines = []
    current = profile["summary"].get("current_role")
    if current:
        current_label = _role_label(current)
        if current_label:
            lines.append(f"Current: {current_label}")
    if profile["roles"]:
        past = [r for r in profile["roles"] if not r.get("is_current")][:3]
        if past:
            past_labels = []
            for role in past:
                label = _role_label(role)
                if label:
                    past_labels.append(label)
            if past_labels:
                lines.append("Past: " + ", ".join(past_labels))
    if profile["summary"]["top_skills"]:
        lines.append("Skills: " + ", ".join(profile["summary"]["top_skills"]))
    if profile["achievements"]:
        achievement_summaries = [
            summary
            for achievement in profile["achievements"][:3]
            if (summary := _achievement_summary(achievement))
        ]
        if achievement_summaries:
            lines.append("Achievements: " + "; ".join(achievement_summaries))
    if profile.get("certifications"):
        certification_summaries = [
            summary
            for certification in profile["certifications"][:3]
            if (summary := _certification_summary(certification))
        ]
        if certification_summaries:
            lines.append("Certifications: " + ", ".join(certification_summaries))
    if profile["goals"]:
        g = profile["goals"][0]
        lines.append(f"Goal: {g.get('description', '')} in {g.get('timeline_years', '?')} years")
    if profile["motivators"]:
        lines.append("Motivators: " + ", ".join(m.get("type", "") for m in profile["motivators"][:3]))
    return " | ".join(lines)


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
            _dedupe_value(row.get("field")),
            _dedupe_value(row.get("year") or row.get("end_year")),
        )
        if key in merged_by_key:
            _merge_profile_row(merged_by_key[key], row)
            continue
        merged_by_key[key] = dict(row)
        merged.append(merged_by_key[key])
    return merged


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
