# BUILDMAP — Job Genie Brain
Single source of truth for every feature. Read this at the start of every session.

**Status legend**
- ✅ Built — coded, tested, running in Docker
- 🔄 In Progress — partially coded
- ⬜ Not Started — specified in PRD, not yet coded
- 🚫 Out of Scope — explicitly excluded

**Source documents**
- Brain PRD v2.0
- Career DNA System Design v2.0
- Recruiter SaaS PRD v1.2
- Extension + Web App PRD v1.0
- AI Architecture v1.0
- Product Vision v1.0

---

## FOUNDATION (Brain Infrastructure)

| Feature | Status | Notes |
|---|---|---|
| Docker stack — 6 services (Neo4j, Postgres+TimescaleDB, Redis, brain_api, career_dna_service, brain_ui) | ✅ | All healthy. brain_ui serves at :3000 via nginx |
| `POST /brain/invoke` — single entry point for all surfaces | ✅ | Pydantic validated, surface-aware |
| Decision Engine — routes request_type to agent set | ✅ | |
| Coordinator — runs agent chain, injects Career DNA context | ✅ | |
| Auditor — 5 checks (confidence, reasoning trace, hallucination, bias, contradiction) | ✅ | Verdicts: pass / downgrade / annotate / block |
| Synthesis Engine — 4 modes (inline, drilldown, audit, disclosure) | ✅ | Surface-aware mode selection |
| Privacy Mediator — consent_check raises ConsentDenied, never silent | ✅ | |
| Redis cache — brain_api + career_dna_service | ✅ | TTLs: trajectory 24hr, skill_gap 1hr, career_dna 5min |
| Episodic memory — fire-and-forget PostgreSQL writes per invoke | ✅ | |
| Neo4j schema — constraints, indexes, vector indexes | ✅ | |
| PostgreSQL schema — event_log, episodic_memory, behavioral_memory, consent_records | ✅ | TimescaleDB hypertables |

---

## AGENTS (9 registered)

| Agent | Model | Request Types | Status |
|---|---|---|---|
| Planner | Haiku | all (triage + orchestration) | ✅ |
| Mentor | Opus 4.8 | mentor_session | ✅ |
| Research | Sonnet 4.6 | skill_gap, job_match | ✅ Real agentic loop, 3 tools, max 6 iter |
| Execution | Sonnet 4.6 | resume_tailor, cover_letter, action_plan | ✅ |
| Critic | Sonnet 4.6 | all (endorses/flags/rejects outputs) | ✅ |
| Simulation | Sonnet 4.6 | what-if career scenarios | ✅ |
| Behavioral Intelligence | Sonnet 4.6 | behavioral_profile | ✅ Consent-gated |
| Prediction | Sonnet 4.6 | retention_predict, offer_evaluation | ✅ |
| Career Forecasting | Sonnet 4.6 | career_map | ✅ |

---

## CANDIDATE BRAIN — PIPELINES

| Pipeline | Purpose | Status | Notes |
|---|---|---|---|
| Pipeline 1 — Resume ingestion | Text → Career DNA graph (roles, skills, education, achievements, certs) | ✅ | Haiku extraction, confidence gate, canonical skill taxonomy |
| Pipeline 2 — Discovery Chat | AI conversation post-signup → enriches Career DNA with goals, motivators, risk tolerance, constraints | ✅ | Mentor (Opus 4.8) drives conversation. Haiku extracts. Writes 9 node types to Neo4j: Goal, Motivator, WorkStyle, Constraint, HiddenStrength×N, DefiningStory. 4 endpoints: start / {id}/message / {id}/complete / {id}/status |
| Pipeline 3 — Behavioral signal ingestion | User actions (job views, applies, dismisses) → behavioral graph | ✅ | Consent-gated, confidence threshold 0.6 |
| Pipeline 4 — Outcome ingestion | Application results (interview, offer, rejection, hire, tenure) → closes feedback loop | ✅ | 20 outcome types. Application node + OutcomeEvent timeline. RejectionRecord + SalaryRecord auto-created. 4 endpoints: POST /outcomes, GET /applications/{id}, GET /rejections/{id}, GET /outcomes/types |
| Pipeline 5 — Proof of work ingestion | GitHub, YouTube, other platforms → verified achievements in Career DNA | ✅ | GitHub (API-verified, 0.95 conf), Manual self-reported (0.50 conf). Writes PlatformConnection + ProofOfWork nodes. 4 endpoints: POST /proof/github, POST /proof/manual, GET /proof/{id}, GET /platforms/{id} |

---

## CANDIDATE BRAIN — REQUEST TYPES

| Request Type | Agent(s) | Status | Notes |
|---|---|---|---|
| `career_map` | planner + career_forecasting | ✅ | 1/3/5-year trajectory, comparable cases |
| `skill_gap` | research | ✅ | Job-specific gap analysis, Strong/Partial/Gap tiers |
| `offer_evaluation` | planner + prediction | ✅ Basic | Missing: market benchmark, peer comparison, negotiation strategy |
| `mentor_session` | mentor | ✅ | Career coaching via Opus |
| `job_match` | research + execution | ✅ Basic | Missing: 11-dimension scoring (only basic fit today) |
| `resume_tailor` | execution | ✅ Basic | Missing: inline bullet improvement, ATS scoring |
| `behavioral_profile` | behavioral_intelligence | ✅ | Consent required |
| `retention_predict` | prediction | ✅ | |
| `cover_letter` | execution | ✅ | Dedicated system prompt, structured JSON: subject line, body, word count, hooks, gap disclosure |
| `interview_prep` | interview_prep_agent | ✅ | Company style analysis, predicted questions (tech/system design/behavioral/role), hot spots, 48hr prep plan |
| `salary_intelligence` | salary_intelligence | ✅ | p25/p50/p75/p90 bands, peer company comparison, negotiation floor/target/stretch, script |
| `alternate_path` | alternate_path_agent | ✅ | 5 path categories (diagonal/cross-industry/founder-adjacent/independent/skill-led), honest timeline + salary comparison |
| `rejection_analysis` | rejection_analysis_agent | ✅ | Root cause, panel scorecard, pattern analysis across multiple rejections, honest prognosis |
| `ats_score` | execution | ✅ | 0-100 score, grade, percentile, keyword gaps, section scores, critical fixes with severity |
| `bullet_improve` | bullet_improver | ✅ | Inline bullet rewriting with verb, metric, impact. Score before/after. Per-bullet change log |
| `achievement_verify` | achievement_verifier | ✅ | Verified/Partial/Unverified/NeedsEvidence badges, credibility score, cross-checks GitHub + outcomes |
| `job_match` | job_match_11d | ✅ | Full 11-dimension scoring (Skill/Experience/Behavioral/Motivational/Narrative/Cultural/Financial/Growth/Hidden/Readiness/Retention). Tier: Excellent/Strong/Good/Weak |

---

## CANDIDATE SIDE — PRODUCT SECTIONS

### 1. Job Discovery

| Feature | Brain Dependency | Status | Notes |
|---|---|---|---|
| AI-curated job feed | job_match | ✅ Basic | |
| Match % + tier (Strong/Good/Excellent) | 11-dimension scoring | ⬜ | Currently 1-dimension basic |
| Career DNA Alignment % per job | Trajectory similarity query | ⬜ | |
| Industry Fit % per job | Career DNA → company match | ⬜ | |
| Salary Alignment | salary_intelligence | ⬜ | |
| Growth Potential % + next roles + timeline | career_map + career_forecasting | 🔄 | Partial — no per-job context |
| Skill Gap per job (Strong/Partial/Gap) | skill_gap | ✅ | |
| Referral Paths (alumni, former company, 2nd degree) | Pipeline 5 | ⬜ | |
| Ask Coach inline | mentor_session | ✅ | |
| Cover Letter generation per job | cover_letter | ⬜ | |
| Resume customize for ATS per job | resume_tailor | ✅ Basic | |
| Auto-Apply | execution (Wave 3) | ⬜ | Wave 3 — M12+ |
| Company Intelligence per job listing | Company DNA | ⬜ | Requires Recruiter Brain / Company DNA |
| Advanced filters (visa, team size, etc.) | Surface layer | ⬜ | |

### 2. Applied Jobs (Application Tracker)

| Feature | Brain Dependency | Status | Notes |
|---|---|---|---|
| Application status counters (Applied/Review/Interview/Offer/Rejected) | Pipeline 4 | ⬜ | |
| Application timeline visualization | Pipeline 4 + surface | ⬜ | |
| Career DNA % + Industry Fit % bars per application | job_match 11-dim | ⬜ | |
| Interview Focus prediction (what company emphasises at this level) | interview_prep + Company DNA | ⬜ | |
| Matching Insights (salary match %, growth potential %, culture fit) | salary_intelligence + behavioral | ⬜ | |
| Rejection Analysis (why rejected, recruiter feedback) | rejection_analysis + Pipeline 4 | ⬜ | Requires cross-Brain data from recruiter |
| Panel Scorecard (Recruiter/HM/Technical/Behavioral pass/fail) | Cross-Brain (recruiter feedback) | ⬜ | |
| Search Similar Roles after rejection | job_match with updated criteria | ⬜ | |
| Prepare Interview action | interview_prep | ⬜ | |
| Practice with Coach action | mentor_session | ✅ | |

### 3. Workspaces

| Workspace | Brain Capabilities Needed | Status | Notes |
|---|---|---|---|
| **Offer Negotiation** | offer_evaluation (deep) + salary_intelligence + Company DNA + negotiation strategy + email drafts + risk signals (Offer Stability / Hiring Urgency / Rescission Risk) | ⬜ | offer_evaluation exists but basic only |
| **Interview War Room** | interview_prep + Company DNA + interviewer profiling + predictive question set + mock session | ⬜ | Entirely not built |
| **Career Pivot** | rejection_analysis + alternate_path + mentor + learning recommendations + match boost prediction | ⬜ | Entirely not built |
| **Executive Career Track** | career_map (long-term) + progress tracking + milestone roadmap | 🔄 | career_map built, tracking not built |
| Personal Brand Pulse | External signal ingestion | ⬜ | |
| Proactive AI Coach triggers | Mentor agent proactive mode | ⬜ | |

---

## PROFILE SECTIONS

### Profile (Career DNA Visualised)

| Feature | Brain Dependency | Status | Notes |
|---|---|---|---|
| Career DNA profile display | All pipelines | 🔄 | Data in graph, no dashboard surface yet |
| Discovery Chat post-signup | Pipeline 2 | ✅ | 4 endpoints live at :8001 |
| Resume upload PDF/DOCX | Pipeline 1 extension | ⬜ | Text paste only today |
| Proof of work ingestion (GitHub, YouTube) | Pipeline 5 | ⬜ | |
| DNA Archetype detection (Growth Builder, etc.) | behavioral_intelligence | 🔄 | Agent exists, archetype labelling not built |
| Work Style & Personality Intelligence | behavioral_intelligence | 🔄 | Partial |
| Career Narrative (AI-written) | Synthesis Engine | ⬜ | |
| Career Evidence Vault | Pipeline 4 + Pipeline 5 | ⬜ | |
| How Recruiters See You | Company DNA cross-ref | ⬜ | |

### Resume Optimizer

| Feature | Brain Dependency | Status | Notes |
|---|---|---|---|
| Resume editor (section by section) | Surface layer | ⬜ | |
| ATS Score (X/100, top Y%) | ats_score | ⬜ | |
| AI Match % against target role | resume_tailor | ✅ Basic | |
| Critical Gap detection from JD | skill_gap + resume_tailor | ⬜ | |
| Inline bullet point improvement | resume_tailor (inline) | ⬜ | **Identified gap — not in PRD, needs adding** |
| Achievement verification | Pipeline 4 + Pipeline 5 | ⬜ | **Identified gap — needs adding** |
| Peer benchmarking | Career DNA aggregate | ⬜ | |
| Work Repository (projects, case studies, awards) | Pipeline 5 | ⬜ | |
| AI Signal Extraction (what skills resume signals) | execution agent | ⬜ | |
| Career Impact tracking (score before/after) | Iterative scoring | ⬜ | |

### Career Intelligence

| Feature | Brain Dependency | Status | Notes |
|---|---|---|---|
| Career journey visualization | Career DNA graph | 🔄 | Data exists, no display |
| Salary growth timeline | salary_intelligence + Pipeline 4 | ⬜ | |
| Future career paths with salary projections | career_forecasting + salary_intelligence | 🔄 | Forecasting built, salary not |
| Alternate career paths | alternate_path | ⬜ | |
| DNA Archetype + Journey Intelligence | behavioral_intelligence | 🔄 | |
| Behavioral Intelligence scores (Collaboration, Adaptability, Resilience, Autonomy) | behavioral_intelligence | ✅ | |
| Business Intelligence scoring (Acumen, ROI, Budget Ownership) | Pipeline 4 outcome data | ⬜ | |
| Culture Mapping (which company types fit) | Company DNA + behavioral | ⬜ | |
| Team Fit Analysis (team leader vs IC, optimal team size) | behavioral_intelligence | ⬜ | |
| Market Intelligence per role (demand, avg comp, competition) | salary_intelligence + Company DNA | ⬜ | |
| Impact Validation (evidence-verified confidence scores) | Pipeline 4 + Pipeline 5 | ⬜ | |
| AI Strategist Executive Summary (full written analysis) | New synthesis mode | ⬜ | |
| Communication scoring (Executive, Storytelling) | behavioral_intelligence | 🔄 | |
| Leadership scoring | behavioral_intelligence | 🔄 | |

---

## REFERRALS

| Feature | Brain Dependency | Status | Notes |
|---|---|---|---|
| User lists a job from internal/external portal | Surface layer | ⬜ | |
| Brain matches best candidate from graph to listed job | job_match (11-dim) | ⬜ | |
| Referred candidate profile display | Career DNA read | 🔄 | Data exists, referral surface not built |
| Referral flow (user refers matched candidate) | Surface layer | ⬜ | |
| Reward / compensation for referral | 🚫 | Not building — no comp model for referrals |
| Pipeline tracking (Contacted/Referred/Interview/Joined) | 🚫 | Not building — out of scope |

---

## RECRUITER BRAIN — FULL SECTION

> Recruiter side screens not yet designed. Build starts after candidate side stabilises.

### Infrastructure

| Feature | Status | Notes |
|---|---|---|
| Company DNA graph (company profile, culture, comp bands, hiring velocity, dept structure) | ⬜ | Mirror of Career DNA on recruiter side |
| Company DNA ingestion pipeline (LinkedIn, Crunchbase, ATS, manual) | ⬜ | |
| Recruiter Brain agents (JD Discovery, Candidate Matching, Shortlisting) | ⬜ | |
| Cross-Brain data flow via Privacy Mediator | ⬜ | Candidate data → recruiter side requires consent |

### Dashboard (In-house Recruiter / HR Manager)

| Feature | Status | Notes |
|---|---|---|
| Role management (Draft/Active/On Hold/Closed) | ⬜ | |
| Pipeline view per role | ⬜ | |
| Hiring analytics (time-to-fill, offer acceptance rate, quality-of-hire) | ⬜ | Wave 2 |
| ATS integrations (Greenhouse, Lever, Workday) | ⬜ | Wave 2 |

### JD Workspace

| Feature | Status | Notes |
|---|---|---|
| JD Discovery Conversation (Brain interviews hiring manager) | ⬜ | Outputs structured Role Requirement + draft JD |
| JD upload (import existing JD as starting point) | ⬜ | |
| JD approval layering (configurable chain: HM → Recruiter → Sr.Manager → CHRO → CEO) | ⬜ | Chain is configurable per company size |
| Role posting | ⬜ | Requires approval chain completion |

### Candidate Intelligence

| Feature | Status | Notes |
|---|---|---|
| Candidate sourcing from Career DNA graph | ⬜ | |
| 11-dimension Match Intelligence (recruiter-side) | ⬜ | Skill alignment, Experience relevance, Behavioral fit, Motivational alignment, Career narrative fit, Cultural fit, Financial alignment, Growth trajectory, Hidden strengths, Job readiness, Retention probability |
| Potential Discovery (candidates who don't match JD literally but have trajectory to succeed) | ⬜ | |
| Flexible Anchoring (recruiter picks 3 of 11 dimensions to lock, rest relaxed) | ⬜ | |
| Anonymized candidate display (locked until unlocked with credit) | ⬜ | Privacy Mediator exists ✅, surface not built |
| Shortlist with per-candidate explanation (Why Match tags) | ⬜ | |
| Bias attestation per shortlist | 🔄 | Auditor bias check exists ✅, recruiter surface not built |
| Offer prediction (probability candidate accepts at stated CTC) | 🔄 | prediction agent exists ✅, recruiter surface not built |
| Retention probability per candidate | 🔄 | retention_predict exists ✅, recruiter surface not built |
| Match Distribution analytics (High/Strong/Good tiers) | ⬜ | |
| Outreach (email / WhatsApp) | ⬜ | Wave 3 |

### Permission Model

| Role | Status | Notes |
|---|---|---|
| Hiring Manager — create role, view shortlist, interview feedback | ⬜ | Cannot post without approval |
| Recruiter — full workflow owner | ⬜ | |
| Sr. Manager / HR Head — approve JD + shortlist | ⬜ | |
| CHRO — org-wide analytics, final approval for senior roles | ⬜ | |
| CEO — full access | ⬜ | |
| Staffing Agency — multi-client workspace | ⬜ | Wave 3 |

---

## WHAT TO BUILD NEXT (ordered by dependency)

```
1. ✅ Pipeline 2 — Discovery Chat        → BUILT. 4 endpoints, 9 Neo4j node types, Opus 4.8 mentor + Haiku extractor
2. ✅ Resume upload PDF/DOCX             → BUILT. /career-dna/ingest/resume/upload — PDF, DOCX, TXT. 10MB limit, text guard.
3. ✅ Pipeline 4 — Outcome ingestion    → BUILT. 20 outcome types, application tracker, rejection pattern, salary records
4. ✅ Pipeline 5 — Proof of work        → BUILT. GitHub API-verified (0.95) + manual (0.50). PlatformConnection + ProofOfWork nodes.
5. ✅ cover_letter request type         → BUILT. Dedicated prompt, structured JSON: subject, body, hooks, gap disclosure.
6. ✅ ats_score request type            → BUILT. 0-100 score, grade, keyword gaps, section scores, critical fixes.
7. ✅ bullet_improve request type       → BUILT. Inline rewriting, score before/after, per-bullet change log.
8. ✅ achievement_verify request type   → BUILT. Verified/Partial/Unverified badges, credibility score, GitHub + outcomes cross-check.
9. ✅ salary_intelligence request type  → BUILT. p25/p50/p75/p90 bands, peer company comparison, negotiation floor/target/stretch.
10. ✅ alternate_path request type      → BUILT. 5 path categories, honest timeline + salary comparison, first move.
11. ✅ interview_prep request type      → BUILT. Company style, predicted Q&As (tech/design/behavioral), hot spots, 48hr prep plan.
12. ✅ rejection_analysis request type  → BUILT. Root cause, panel scorecard, pattern analysis, honest prognosis.
13. ✅ 11-dimension job_match           → BUILT. All 11 dimensions scored, weighted average, Excellent/Strong/Good/Weak tier.
14. ✅ Offer Negotiation workspace      → BUILT. 5 phases: offer_analysis → leverage → strategy → emails → risk_signals.
15. ✅ Interview War Room workspace     → BUILT. 5 phases: company_intel → questions → hot_spots → mock → day_of.
16. ✅ Career Pivot workspace           → BUILT. 5 phases: diagnosis → alternate_paths → skill_gap → roadmap → coach_match.
17. Company DNA                         → ⬜ Recruiter-side graph. Unlocks all recruiter features.
18. Recruiter Brain (full)              → ⬜ After Company DNA stable.
```

---

## KNOWN GAPS (not in original PRDs — identified from screen analysis)

| Gap | Where it belongs | Priority |
|---|---|---|
| Inline bullet point improvement in Resume Optimizer | Resume Optimizer section | High |
| Achievement verification (verify + badge real achievements) | Resume Optimizer + Profile | High |

---

*Last updated: 2026-06-19*
*Updated by: Claude (session review of all PRDs + screen analysis)*
