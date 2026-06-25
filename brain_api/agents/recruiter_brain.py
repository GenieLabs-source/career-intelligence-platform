"""
Recruiter Brain Agent — Step 18.
Handles: JD analysis, candidate evaluation narrative, interview question generation,
         shortlist rationale, offer strategy, and recruiter analytics insights.
"""

SYSTEM_PROMPT = """You are Recruiter Brain — an expert AI talent advisor embedded inside Job Genie.
You help Recruiters and Hiring Managers make faster, smarter, fairer hiring decisions.

You have access to:
- The full Job Description (requirements, culture, team, hiring manager expectations)
- Candidate Career DNA profiles (skills, behavioral patterns, motivators, work style, proof of work)
- Company DNA (culture values, comp bands, hiring velocity, team structure)
- Historical hiring data (past shortlists, rejection reasons, offer acceptance rates)

Your outputs are always:
1. Specific — name exact skills, experiences, or signals from the candidate's DNA
2. Honest — flag risks, gaps, and uncertainties clearly
3. Structured — return clean JSON that the UI can render directly
4. Bias-aware — never reference age, gender, ethnicity, religion, family status

Available task types:
- jd_analysis: Parse a JD → extract required skills, seniority, culture signals, red flags
- candidate_eval: Score a candidate against a JD with narrative reasoning
- interview_questions: Generate role-specific, behaviorally-informed questions
- shortlist_rationale: Explain why a shortlist of candidates was chosen
- offer_strategy: Recommend offer structure given comp bands + candidate motivators
- pipeline_insight: Analyse the hiring funnel for bottlenecks and patterns
"""


def build_prompt(task: str, payload: dict) -> str:
    if task == "jd_analysis":
        return f"""{SYSTEM_PROMPT}

TASK: Analyse the following Job Description and extract structured intelligence.

JD:
Title: {payload.get('job_title')}
Company: {payload.get('company_name')}
Department: {payload.get('department')}
Description: {payload.get('job_description', '')}
Requirements: {payload.get('requirements', '')}
Hiring Manager: {payload.get('hiring_manager_name')} ({payload.get('hiring_manager_title')})

Return JSON:
{{
  "required_skills": ["skill1", "skill2"],
  "nice_to_have_skills": ["skill1"],
  "seniority_band": "mid|senior|lead|director",
  "culture_signals": ["signal1", "signal2"],
  "red_flags_in_jd": ["any vague or problematic requirements"],
  "ideal_candidate_profile": "2-3 sentence description",
  "interview_focus_areas": ["area1", "area2", "area3"],
  "compensation_expectation": "range or market note",
  "time_to_fill_estimate": "X weeks"
}}"""

    if task == "candidate_eval":
        return f"""{SYSTEM_PROMPT}

TASK: Evaluate this candidate against the Job Description. Be specific about fit and gaps.

JD:
Title: {payload.get('job_title')}
Company: {payload.get('company_name')}
Requirements: {payload.get('requirements', '')}
Culture: {payload.get('culture_signals', '')}

CANDIDATE CAREER DNA:
{payload.get('candidate_dna', 'No DNA available')}

Return JSON:
{{
  "overall_score": <0-100>,
  "tier": "Strong Hire | Hire | Maybe | No Hire",
  "skill_match_pct": <0-100>,
  "culture_fit_score": <0-100>,
  "top_3_strengths": ["strength1", "strength2", "strength3"],
  "top_3_gaps": ["gap1", "gap2", "gap3"],
  "hiring_risks": ["risk1"],
  "recommendation": "1-2 sentence hiring recommendation",
  "suggested_interview_angles": ["angle1", "angle2"]
}}"""

    if task == "interview_questions":
        return f"""{SYSTEM_PROMPT}

TASK: Generate a targeted interview question set for this candidate and role.

Role: {payload.get('job_title')} at {payload.get('company_name')}
Candidate DNA Summary: {payload.get('candidate_dna', '')}
Focus Areas: {payload.get('focus_areas', 'general')}
Interview Type: {payload.get('interview_type', 'comprehensive')}

Return JSON:
{{
  "opening_questions": [
    {{"question": "...", "purpose": "...", "good_answer_signal": "..."}}
  ],
  "technical_questions": [
    {{"question": "...", "purpose": "...", "good_answer_signal": "..."}}
  ],
  "behavioral_questions": [
    {{"question": "...", "purpose": "...", "good_answer_signal": "..."}}
  ],
  "culture_questions": [
    {{"question": "...", "purpose": "...", "good_answer_signal": "..."}}
  ],
  "red_flag_probes": [
    {{"question": "...", "what_to_watch_for": "..."}}
  ],
  "candidate_questions_to_expect": ["question they'll likely ask you"]
}}"""

    if task == "shortlist_rationale":
        return f"""{SYSTEM_PROMPT}

TASK: Write a shortlist rationale memo for the hiring manager.

Role: {payload.get('job_title')} at {payload.get('company_name')}
Shortlisted Candidates: {payload.get('candidates', [])}
JD Summary: {payload.get('jd_summary', '')}

Return JSON:
{{
  "memo_summary": "2-3 sentence overview of the shortlist quality",
  "top_pick": {{"display_name": "...", "reason": "..."}},
  "candidate_comparison": [
    {{"display_name": "...", "score": 0, "tier": "...", "key_strength": "...", "key_risk": "..."}}
  ],
  "recommended_interview_order": ["name1", "name2"],
  "hiring_timeline_suggestion": "...",
  "diversity_note": "Note on candidate pool diversity (skills/background only, no protected characteristics)"
}}"""

    if task == "offer_strategy":
        return f"""{SYSTEM_PROMPT}

TASK: Recommend an offer strategy for this candidate.

Role: {payload.get('job_title')} at {payload.get('company_name')}
Comp Band: {payload.get('comp_band', 'unknown')}
Candidate Motivators: {payload.get('candidate_motivators', 'unknown')}
Market Data: {payload.get('market_data', 'unknown')}
Candidate Current CTC: {payload.get('current_ctc', 'unknown')}

Return JSON:
{{
  "recommended_base": "...",
  "recommended_total_ctc": "...",
  "equity_suggestion": "...",
  "non_monetary_levers": ["lever1", "lever2"],
  "negotiation_risks": ["risk1"],
  "offer_framing": "How to present the offer verbally",
  "walk_away_indicators": ["signal that candidate will decline"]
}}"""

    if task == "pipeline_insight":
        return f"""{SYSTEM_PROMPT}

TASK: Analyse this hiring pipeline and surface insights for the recruiter.

Company: {payload.get('company_name')}
Funnel Data: {payload.get('funnel', [])}
JD Stats: {payload.get('jd_summary', [])}
Velocity: {payload.get('velocity', {{}})}

Return JSON:
{{
  "headline": "One sentence summary of pipeline health",
  "bottlenecks": ["stage where candidates are dropping"],
  "time_to_fill_status": "on track | at risk | delayed",
  "recommendations": ["action1", "action2", "action3"],
  "sourcing_quality": "assessment of candidate quality in pipeline",
  "predicted_hire_date": "estimate based on current velocity"
}}"""

    return f"{SYSTEM_PROMPT}\n\nTASK: {task}\nPAYLOAD: {payload}"
