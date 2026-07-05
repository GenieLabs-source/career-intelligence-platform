from __future__ import annotations

import json
import os
import uuid
from typing import Any

from anthropic import AsyncAnthropic

from ..graph.neo4j_client import run_query, run_write
from .canonicalizer import canonicalize_batch

_client = AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

EXTRACTION_SYSTEM = """You are a structured résumé extraction agent.
Extract all information and return valid JSON conforming to this schema:
{
  "work_history": [
    {
      "title_raw": "string",
      "title_canonical": "string",
      "title_confidence": 0.0-1.0,
      "employer_raw": "string",
      "employer_canonical": "string",
      "employer_confidence": 0.0-1.0,
      "start_date": "YYYY-MM or YYYY",
      "end_date": "YYYY-MM or present",
      "is_current": boolean,
      "employment_type": "full_time|part_time|contract|freelance",
      "location_raw": "string",
      "description": "string"
    }
  ],
  "education": [
    {
      "institution_raw": "string",
      "institution_canonical": "string",
      "degree_type": "bachelor|master|phd|diploma|certificate|other",
      "field": "string",
      "start_year": integer or null,
      "end_year": integer or null,
      "gpa": float or null,
      "honors": "string or null"
    }
  ],
  "skills": [
    {
      "skill_raw": "string",
      "canonical_confidence": 0.0-1.0,
      "proficiency_inferred": 0.0-1.0,
      "proficiency_confidence": 0.0-1.0,
      "years_mentioned": float or null,
      "context_snippets": ["string"]
    }
  ],
  "achievements": [
    {
      "description": "string",
      "metric_type": "percentage|absolute|ratio|time|qualitative",
      "metric_value": float or null,
      "metric_unit": "string or null",
      "context": "string",
      "in_role_sequence": integer
    }
  ],
  "certifications": [
    {
      "name": "string",
      "issuer": "string",
      "year": integer or null
    }
  ]
}
Rules:
- title_canonical: normalize to standard job title (e.g. "Sr. SWE" → "Senior Software Engineer")
- all confidence values: 0.0-1.0 floats
- if unknown, omit the field
- in_role_sequence: 1 = most recent role"""


async def ingest_resume(person_id: str, resume_text: str) -> dict[str, Any]:
    """
    Full resume ingestion pipeline.
    Phase 2: writes work history, education, achievements, skills (with real canonicalization).
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key or api_key.startswith(("placeholder", "sk-ant-...")):
        return {
            "status": "error",
            "reason": "missing_anthropic_api_key",
            "message": "Set ANTHROPIC_API_KEY to enable resume extraction.",
        }

    # ── Step 1: LLM extraction ──────────────────────────────────────────────
    response = await _client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=4096,
        system=EXTRACTION_SYSTEM,
        messages=[{"role": "user", "content": f"Résumé text:\n\n{resume_text}"}],
    )
    raw = response.content[0].text.strip()
    tokens_used = response.usage.input_tokens + response.usage.output_tokens

    # Strip markdown code fences the model sometimes wraps around JSON
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]          # drop opening fence + language tag line
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.rsplit("```", 1)[0].strip()  # drop closing fence

    try:
        extraction = json.loads(raw)
    except json.JSONDecodeError:
        return {"status": "error", "reason": "extraction_parse_failed", "raw": raw[:300]}

    stats = {"nodes_created": 0, "edges_created": 0, "skipped": 0, "review_queue": []}

    # ── Step 2: Work history ────────────────────────────────────────────────
    for i, role in enumerate(extraction.get("work_history", []), start=1):
        if role.get("title_confidence", 0) < 0.5:
            stats["skipped"] += 1
            stats["review_queue"].append({"type": "role", "reason": "low_title_confidence", "data": role.get("title_raw")})
            continue

        role_id = str(uuid.uuid4())
        employer_id = _canonical_id("employer", role.get("employer_canonical", "unknown"))

        await run_write(
            """
            MERGE (p:Person {id: $person_id})
            MERGE (e:Employer {canonical_id: $employer_id})
              ON CREATE SET e.name_canonical = $employer_name,
                            e.name_raw = $employer_raw,
                            e.schema_version = 1
            CREATE (r:Role {
              id: $role_id,
              title_raw: $title_raw,
              title_canonical: $title_canonical,
              seniority_band: $seniority,
              function_canonical: $function,
              start_date: date($start_date),
              is_current: $is_current,
              employment_type: $employment_type,
              description: $description,
              schema_version: 1
            })
            MERGE (p)-[:HELD_ROLE {sequence: $sequence}]->(r)
            MERGE (r)-[:AT_EMPLOYER]->(e)
            """,
            {
                "person_id": person_id,
                "employer_id": employer_id,
                "employer_name": role.get("employer_canonical", ""),
                "employer_raw": role.get("employer_raw", ""),
                "role_id": role_id,
                "title_raw": role.get("title_raw", ""),
                "title_canonical": role.get("title_canonical", ""),
                "seniority": _infer_seniority(role.get("title_canonical", "")),
                "function": _infer_function(role.get("title_canonical", "")),
                "start_date": _normalize_date(role.get("start_date", "2020")),
                "is_current": role.get("is_current", False),
                "employment_type": role.get("employment_type", "full_time"),
                "description": role.get("description", ""),
                "sequence": i,
            },
        )
        stats["nodes_created"] += 2
        stats["edges_created"] += 2

        # Achievements for this role
        for ach in extraction.get("achievements", []):
            if ach.get("in_role_sequence") == i:
                ach_id = str(uuid.uuid4())
                await run_write(
                    """
                    MATCH (r:Role {id: $role_id})
                    CREATE (a:Achievement {
                      id: $ach_id,
                      description: $description,
                      metric_type: $metric_type,
                      metric_value: $metric_value,
                      metric_unit: $metric_unit,
                      schema_version: 1
                    })
                    MERGE (r)-[:HAS_ACHIEVEMENT]->(a)
                    """,
                    {
                        "role_id": role_id,
                        "ach_id": ach_id,
                        "description": ach.get("description", ""),
                        "metric_type": ach.get("metric_type", "qualitative"),
                        "metric_value": ach.get("metric_value"),
                        "metric_unit": ach.get("metric_unit"),
                    },
                )
                stats["nodes_created"] += 1
                stats["edges_created"] += 1

    # ── Step 3: Education ───────────────────────────────────────────────────
    for edu in extraction.get("education", []):
        edu_id = str(uuid.uuid4())
        inst_id = _canonical_id("inst", edu.get("institution_canonical") or edu.get("institution_raw", "unknown"))

        await run_write(
            """
            MERGE (p:Person {id: $person_id})
            MERGE (inst:Institution {canonical_id: $inst_id})
              ON CREATE SET inst.name = $inst_name, inst.schema_version = 1
            CREATE (d:Degree {
              id: $edu_id,
              degree_type: $degree_type,
              field: $field,
              start_year: $start_year,
              end_year: $end_year,
              gpa: $gpa,
              honors: $honors,
              schema_version: 1
            })
            MERGE (p)-[:EARNED_DEGREE]->(d)
            MERGE (d)-[:FROM_INSTITUTION]->(inst)
            """,
            {
                "person_id": person_id,
                "inst_id": inst_id,
                "inst_name": edu.get("institution_canonical") or edu.get("institution_raw", ""),
                "edu_id": edu_id,
                "degree_type": edu.get("degree_type", "other"),
                "field": edu.get("field", ""),
                "start_year": edu.get("start_year"),
                "end_year": edu.get("end_year"),
                "gpa": edu.get("gpa"),
                "honors": edu.get("honors"),
            },
        )
        stats["nodes_created"] += 2
        stats["edges_created"] += 2

    # ── Step 4: Skills with real canonicalization ────────────────────────────
    raw_skills = extraction.get("skills", [])
    raw_skill_names = [s.get("skill_raw", "") for s in raw_skills]

    if raw_skill_names:
        canonical_results = await canonicalize_batch(raw_skill_names)

        for skill_data, (canonical_id, canon_conf) in zip(raw_skills, canonical_results):
            if canonical_id is None or canon_conf < 0.80:
                stats["review_queue"].append({
                    "type": "skill",
                    "reason": "low_canonical_confidence",
                    "raw": skill_data.get("skill_raw"),
                    "confidence": canon_conf,
                })
                continue

            await run_write(
                """
                MATCH (p:Person {id: $person_id})
                MERGE (s:Skill {canonical_id: $skill_id})
                  ON CREATE SET s.name = $skill_name, s.schema_version = 1
                MERGE (p)-[hs:HAS_SKILL]->(s)
                ON CREATE SET
                  hs.proficiency       = $proficiency,
                  hs.years_of_use      = $years,
                  hs.confidence        = $confidence,
                  hs.canonical_conf    = $canon_conf,
                  hs.source            = 'resume',
                  hs.is_primary        = $is_primary
                ON MATCH SET
                  hs.proficiency = CASE
                    WHEN $confidence > hs.confidence THEN $proficiency
                    ELSE hs.proficiency END,
                  hs.confidence     = CASE WHEN $confidence > hs.confidence THEN $confidence ELSE hs.confidence END,
                  hs.canonical_conf = CASE WHEN $canon_conf > hs.canonical_conf THEN $canon_conf ELSE hs.canonical_conf END
                """,
                {
                    "person_id": person_id,
                    "skill_id": canonical_id,
                    "skill_name": skill_data.get("skill_raw", ""),
                    "proficiency": skill_data.get("proficiency_inferred", 0.5),
                    "years": skill_data.get("years_mentioned"),
                    "confidence": skill_data.get("proficiency_confidence", 0.5),
                    "canon_conf": canon_conf,
                    "is_primary": skill_data.get("proficiency_inferred", 0) >= 0.7,
                },
            )
            stats["nodes_created"] += 1
            stats["edges_created"] += 1

    # ── Step 5: Certifications ───────────────────────────────────────────────
    for cert in extraction.get("certifications", []):
        await run_write(
            """
            MERGE (p:Person {id: $person_id})
            MERGE (c:Certification {name: $name, issuer: $issuer})
              ON CREATE SET c.schema_version = 1
            MERGE (p)-[:HAS_CERTIFICATION {year: $year}]->(c)
            """,
            {
                "person_id": person_id,
                "name": cert.get("name", ""),
                "issuer": cert.get("issuer", ""),
                "year": cert.get("year"),
            },
        )
        stats["edges_created"] += 1

    # ── Write to semantic memory so scoring/query builder always has latest data ──
    try:
        from memory import semantic, episodic, behavioral

        # Current title and experience
        work_history = extraction.get("work_history", [])
        current_role = next((r for r in work_history if r.get("is_current")), work_history[0] if work_history else {})
        current_title = current_role.get("title_canonical") or current_role.get("title_raw", "")

        # Experience years from date span
        exp_years = 0
        for r in work_history:
            try:
                start = int(str(r.get("start_date", "0"))[:4])
                end_raw = str(r.get("end_date", "2026"))
                end = 2026 if "present" in end_raw.lower() else int(end_raw[:4])
                exp_years += max(0, end - start)
            except Exception:
                pass

        # Skills list
        skill_names = [s.get("skill_raw", "") for s in raw_skills if s.get("skill_raw")]

        semantic_facts = [
            {"fact_type": "career_intent", "fact_key": "current_title",    "fact_value": current_title,    "confidence": 0.95},
            {"fact_type": "career_intent", "fact_key": "experience_years",  "fact_value": str(exp_years),   "confidence": 0.9},
            {"fact_type": "career_intent", "fact_key": "resume_ingested",   "fact_value": True,             "confidence": 1.0},
        ]
        for skill in skill_names[:30]:
            if skill:
                semantic_facts.append({"fact_type": "skills", "fact_key": skill.lower(), "fact_value": skill, "confidence": 0.85})

        await semantic.upsert_many(person_id, semantic_facts, source="resume_pipeline")

        # Grant behavioral consent — uploading resume implies consent
        await behavioral.grant_consent(person_id, source="resume_upload")

        # Log the event
        await episodic.write_event(
            person_id=person_id,
            turn_type="resume_uploaded",
            content={
                "current_title": current_title,
                "experience_years": exp_years,
                "skills_count": len(skill_names),
                "work_history_entries": len(work_history),
            },
            source="resume_pipeline",
        )
    except Exception as mem_exc:
        # Memory write is best-effort — never block resume ingestion
        import logging
        logging.getLogger("resume_pipeline").warning("Memory write failed (non-fatal): %s", mem_exc)

    return {
        "status": "ok",
        "person_id": person_id,
        "nodes_created": stats["nodes_created"],
        "edges_created": stats["edges_created"],
        "work_history_entries": len(extraction.get("work_history", [])),
        "education_entries": len(extraction.get("education", [])),
        "skills_extracted": len(raw_skills),
        "skills_written": stats["nodes_created"] - (len(extraction.get("work_history", [])) * 2),
        "certifications": len(extraction.get("certifications", [])),
        "skipped": stats["skipped"],
        "review_queue_size": len(stats["review_queue"]),
        "tokens_used": tokens_used,
    }


# ── Helpers ──────────────────────────────────────────────────────────────────

def _canonical_id(prefix: str, name: str) -> str:
    return f"{prefix}:{name.lower().replace(' ', '-').replace(',', '').replace('.', '')[:60]}"


def _normalize_date(raw: str) -> str:
    if not raw or raw.lower() in ("present", "current", "now"):
        return "2026-01-01"
    if len(raw) == 4:
        return f"{raw}-01-01"
    if len(raw) == 7:
        return f"{raw}-01"
    return raw[:10]


def _infer_seniority(title: str) -> str:
    t = title.lower()
    if any(x in t for x in ("vp ", "vice president", "director", "head of", "chief", "cto", "ceo", "coo", "cpo")):
        return "exec"
    if any(x in t for x in ("principal", "staff", "distinguished", "fellow")):
        return "principal"
    if any(x in t for x in ("lead", "manager", "senior", "sr.", "sr ")):
        return "senior"
    if any(x in t for x in ("associate", "junior", "jr.", "jr ", "entry")):
        return "junior"
    return "mid"


def _infer_function(title: str) -> str:
    t = title.lower()
    if any(x in t for x in ("engineer", "developer", "sde", "backend", "frontend", "fullstack", "devops", "sre", "platform")):
        return "engineering"
    if any(x in t for x in ("product manager", " pm ", "product owner", "product lead", "product director")):
        return "product"
    if any(x in t for x in ("marketing", "growth", "demand gen", "gtm", "brand", "content", "seo")):
        return "marketing"
    if any(x in t for x in ("design", "ux", "ui ", "user experience", "user interface")):
        return "design"
    if any(x in t for x in ("data", "analytics", "analyst", "ml ", "ai ", "machine learning", "scientist")):
        return "data"
    if any(x in t for x in ("sales", "account", "business development", "revenue")):
        return "sales"
    if any(x in t for x in ("operations", "ops", "supply chain", "program manager")):
        return "operations"
    return "general"
