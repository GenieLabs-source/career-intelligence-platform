# BUILDMAP — Job Genie Brain
Single source of truth for every feature. Read this at the start of every session.

**Status legend**
- ✅ Built — coded, committed, running
- 🔄 In progress
- ⬜ Planned

---

## Core Infrastructure
- ✅ Docker Compose — brain_api, career_dna_service, postgres, redis, neo4j, ui
- ✅ Postgres schema — episodic_memory, semantic_memory, behavioral_memory, consent_records, event_log, discovered_jobs
- ✅ Redis cache with auth (no anonymous access)
- ✅ Neo4j graph — career trajectory, skills, companies

---

## Memory System (`memory/`)
- ✅ `semantic.py` — structured career facts; `upsert_fact`, `upsert_many`, `get_career_dna(person_id)`
- ✅ `episodic.py` — append-only event log; `write_event`, `get_recent_events`, `get_job_interactions`
- ✅ `behavioral.py` — consent-gated psychological traits; `upsert_attribute`, `get_profile`
- ✅ Connected to resume pipeline — writes current_title, skills, experience on ingestion
- ✅ Connected to onboarding — writes target_role, locations, salary, job_types
- ✅ Connected to job interactions — logs job_saved, job_applied, job_dismissed from UI
- ✅ Connected to Brain API — writes brain_invoke events on every agent call
- ✅ Behavioral consent auto-granted on resume upload

---

## Resume Ingestion (`career_dna_service/ingestion/`)
- ✅ PDF/DOCX parsing (`file_parser.py`)
- ✅ Claude extraction — work history, skills, education, certifications
- ✅ Neo4j graph write — Person → Role → Skill nodes
- ✅ Skill canonicalisation (`canonicalizer.py`)
- ✅ Writes semantic memory on ingestion (current_title, skills, experience_years)
- ✅ Grants behavioral consent on upload
- ✅ Logs `resume_uploaded` to episodic memory

---

## Job Discovery (`career_dna_service/job_scraper/`)
- ✅ `_build_search_queries()` — builds targeted queries from career_dna
  - Uses target_role + experience prefix (Senior/Junior) + top skills + locations
  - e.g. "Senior Product Manager Bangalore", "Senior PM React remote"
- ✅ SerpAPI Google Jobs — via, thumbnail, salary, job_type captured
- ✅ `_score_job_for_seeker()` — 5-factor local scoring (no API cost)
  - Title 30%, Skills 30%, Experience 20%, Location 10%, Salary 10%
- ✅ Jobs stored in `discovered_jobs`, ordered match_score DESC
- ✅ `scrape-for-person` endpoint — merges semantic memory + onboarding before pipeline
- ✅ `/jobs/interaction` endpoint — logs save/apply/dismiss to episodic memory
- ✅ Scheduler runs pipeline periodically

---

## Brain API (`brain_api/`)
- ✅ Agent orchestrator — routes requests to correct agent ensemble
- ✅ Agents: mentor, planner, career_forecasting, interview_prep, salary_intelligence, simulation, etc.
- ✅ `job_match_11d` — 11-dimension match report for **recruiters** (not job seekers)
- ✅ `job_query_generator` — AI-enhanced search queries (used when Anthropic credits available)
- ✅ Episodic memory write on every Brain invoke (fire-and-forget)
- ✅ Auditor checks every output before returning to user

---

## UI (`ui/index.html`)
- ✅ Landing page + Google auth
- ✅ Onboarding — target role (text input), job functions, job type, locations, salary expectation
- ✅ Starity-design job cards — dark navy match badge, company logo, via platform, salary
- ✅ Hover panel — Career DNA / Industry / Salary alignment when scores exist
- ✅ "Analyse Career DNA Match" CTA → `_runJobMatch()` → Brain per-card analysis
- ✅ Quick Apply (links to job URL) + logs `job_applied` to episodic memory
- ✅ Bookmark → logs `job_saved` to episodic memory
- ✅ Job detail modal — description, alignment breakdown, apply link
- ✅ Application Tracker
- ✅ Career Coach portal
- ✅ Recruiter portal
- ✅ Resume upload page

---

## Security
- ✅ XSS prevention — all user-controlled strings escaped
- ✅ Postgres not exposed on external ports
- ✅ Redis requires auth password
- ✅ `.env` excluded from git (`.gitignore`)
- ✅ `.env.example` with placeholder values committed

---

## Known Gaps / Next Steps
- ⬜ Behavioral attributes not yet written from coach sessions (schema ready, writes not wired)
- ⬜ Re-scoring existing jobs when career DNA changes (scorer.py ready, trigger not built)
- ⬜ Salary expectation field not shown in Profile page for editing
- ⬜ Anthropic API credits needed for AI query generation + Brain analysis
