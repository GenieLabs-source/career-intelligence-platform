from __future__ import annotations

"""
Job scorer — 5-factor seeker alignment (no hardcoded profiles).

Used as a standalone utility when scoring outside the pipeline
(e.g. re-scoring existing jobs when career DNA changes).

Factors:
  Title match       30% — target role keywords in job title
  Skills match      30% — candidate skills found in job description
  Experience match  20% — required years vs candidate years
  Location match    10% — job location in preferred locations / remote
  Salary match      10% — rough numeric overlap of salary ranges

Import and call score_job() with a ParsedJob and a career_dna dict.
The career_dna dict is built from semantic memory via memory.semantic.get_career_dna().
"""

import re
from typing import Any

from .models import ParsedJob, ScoredJob, ContactInfo


def score_job(
    job: ParsedJob,
    career_dna: dict[str, Any],
    contact: ContactInfo | None = None,
) -> ScoredJob:
    """
    Score a job against a candidate's career DNA.

    career_dna keys (from semantic memory or onboarding):
      target_title / target_role : str   — the role the person wants
      skills / core_skills        : list  — candidate's skills
      preferred_locations         : list
      job_types                   : list  — ["full-time", "remote", ...]
      experience_years            : str   — "5 years" or "5"
      salary_expectation          : str   — "₹20-30 LPA" or "$120k"
    """
    target_role  = (career_dna.get("target_title") or career_dna.get("target_role") or "").lower()
    skills       = [s.lower() for s in (career_dna.get("core_skills") or career_dna.get("skills", []))]
    exp_years    = career_dna.get("experience_years", "")
    pref_locs    = [l.lower() for l in (career_dna.get("preferred_locations") or career_dna.get("locations", []))]
    salary_exp   = (career_dna.get("salary_expectation") or "").lower()
    job_types    = [str(j).lower() for j in career_dna.get("job_types", [])]
    is_remote_ok = any("remote" in j for j in job_types)

    job_title    = job.title.lower()
    job_desc     = job.description.lower()
    job_loc      = job.location.lower()
    job_sal      = job.salary.lower() if hasattr(job, "salary") else ""

    reasons, red_flags = [], []

    # ── 1. Title match (30%) ─────────────────────────────────────────────────
    title_score = 60  # neutral default when no target set
    if target_role:
        role_words = [w for w in target_role.split() if len(w) > 2
                      and w not in {"and", "the", "for", "with", "in", "at"}]
        matched = sum(1 for w in role_words if w in job_title)
        title_score = round((matched / len(role_words)) * 100) if role_words else 60
        if target_role in job_title:
            title_score = min(100, title_score + 20)
        if title_score >= 70:
            reasons.append(f"Role aligns with your target: {job.title}")

    # ── 2. Skills match (30%) ────────────────────────────────────────────────
    skill_score = 50
    if skills:
        matched_skills = [s for s in skills if s in job_desc or s in job_title]
        skill_score = round((len(matched_skills) / min(len(skills), 10)) * 100)
        if matched_skills:
            reasons.append(f"Matches your skills: {', '.join(matched_skills[:3])}")

    # ── 3. Experience match (20%) ────────────────────────────────────────────
    exp_score = 70
    try:
        candidate_yrs = int(str(exp_years).split()[0]) if exp_years else 0
        req_match = re.search(r'(\d+)\s*[\+\-–]?\s*(?:\d+\s*)?years?', job_desc)
        if req_match and candidate_yrs > 0:
            req_min = int(req_match.group(1))
            if candidate_yrs >= req_min:
                exp_score = 90 if candidate_yrs <= req_min + 4 else 75
                reasons.append(f"Your {candidate_yrs}yr experience meets the {req_min}yr requirement")
            else:
                gap = req_min - candidate_yrs
                exp_score = max(20, 70 - gap * 15)
                red_flags.append(f"Requires {req_min}+ years; you have {candidate_yrs}")
    except Exception:
        pass

    # ── 4. Location match (10%) ──────────────────────────────────────────────
    loc_score = 50
    job_type_raw = getattr(job, "job_type", "").lower() if hasattr(job, "job_type") else ""
    if "remote" in job_loc or "remote" in job_type_raw:
        loc_score = 90 if is_remote_ok else 75
        reasons.append("Remote position")
    elif pref_locs:
        if any(pl in job_loc or job_loc in pl for pl in pref_locs):
            loc_score = 95
            reasons.append(f"Located in your preferred area: {job.location}")
        else:
            loc_score = 30

    # ── 5. Salary match (10%) ────────────────────────────────────────────────
    sal_score = 60
    if job_sal and salary_exp:
        def _nums(s: str) -> list[float]:
            return [float(x) for x in re.findall(r'\d+(?:\.\d+)?', s)]
        j_nums, e_nums = _nums(job_sal), _nums(salary_exp)
        if j_nums and e_nums:
            if max(j_nums) >= min(e_nums):
                sal_score = 90
                reasons.append("Salary meets your expectation")
            else:
                sal_score = 35

    # ── Weighted total ────────────────────────────────────────────────────────
    overall = round(
        title_score * 0.30 +
        skill_score * 0.30 +
        exp_score   * 0.20 +
        loc_score   * 0.10 +
        sal_score   * 0.10
    )
    overall = max(0, min(overall, 100))
    quality = "High" if overall >= 80 else ("Medium" if overall >= 60 else "Low")

    return ScoredJob(
        **job.model_dump(),
        match_score=overall,
        match_quality=quality,
        match_reasons=" · ".join(reasons[:3]) if reasons else "",
        red_flags=" · ".join(red_flags) if red_flags else "None",
        contact=contact,
    )
