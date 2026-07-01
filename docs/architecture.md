# Job Genie — Architecture

## Overview

Job Genie is a career intelligence platform built for **all job seekers**, not a specific role or industry. It combines a single-page web app (SPA), two backend services, and a three-layer memory system.

---

## System Components

```
Browser (ui/index.html)
    │
    ├── Career DNA Service  :8001  (Python / FastAPI)
    │       ├── Resume ingestion → Neo4j graph + semantic memory
    │       ├── Job discovery → SerpAPI → 5-factor scoring → Postgres
    │       ├── Job interaction tracking → episodic memory
    │       └── Application tracker, proofs of work
    │
    └── Brain API           :8000  (Python / FastAPI)
            ├── Agent orchestrator (job_query_generator, mentor, planner, etc.)
            ├── Episodic memory write on every Brain invoke
            └── Recruiter-facing: job_match_11d, recruiter_brain
```

---

## Memory System (`memory/`)

Three layers, all backed by Postgres:

### Semantic Memory (`memory/semantic.py`)
Structured facts about a person's career intent. Written by:
- Resume pipeline → current title, skills, experience years
- Onboarding endpoint → target role, salary expectation, locations, job types

Read by:
- Job pipeline → `semantic.get_career_dna(person_id)` merges resume + onboarding data
- Query builder → uses target_role, skills, locations to build search strings

Fact types: `career_intent` | `skills` | `preference` | `salary` | `constraint`

### Episodic Memory (`memory/episodic.py`)
Append-only event log. Written by:
- Resume pipeline → `resume_uploaded`
- Onboarding endpoint → `onboarding_completed`
- UI interaction endpoint → `job_saved` | `job_applied` | `job_dismissed` | `job_viewed`
- Brain API → `brain_invoke` on every agent call

### Behavioral Memory (`memory/behavioral.py`)
Inferred psychological traits, consent-gated. Written by:
- Career coach interactions (risk tolerance, work style, motivators)
- Requires `behavioral_profile` consent — auto-granted on resume upload

---

## Job Discovery Pipeline (`career_dna_service/job_scraper/`)

```
1. /jobs/scrape-for-person called (after onboarding + resume upload)
        │
2. Write onboarding facts → semantic memory
        │
3. Read semantic memory → merge resume data + onboarding → full career_dna
        │
4. _build_search_queries(career_dna)
        e.g. "Senior Product Manager Bangalore"
             "Senior Product Manager React Bangalore"
             "Product Manager remote"
        Uses: target_role + experience prefix (Senior/Junior) + top skills + locations
        │
5. SerpAPI Google Jobs (up to 8 queries × 8 results ≈ 64 jobs)
        Returns: title, company, location, salary, via (LinkedIn/Naukri), thumbnail
        │
6. _score_job_for_seeker(job_data, career_dna)  — local, instant, no API cost
        Title match       30%
        Skills match      30%
        Experience match  20%
        Location match    10%
        Salary match      10%
        │
7. Store in Postgres (discovered_jobs), ordered match_score DESC
        │
8. UI fetches /jobs → renderJobs() → Starity card layout
```

---

## Job Scoring — Seeker vs Recruiter

| Audience | Scorer | Location |
|----------|--------|----------|
| **Job Seeker** | 5-factor local (`_score_job_for_seeker`, `scorer.py`) | `run_scrape.py` |
| **Recruiter** | 11-dimension Brain AI (`job_match_11d`) | `brain_api/agents/job_match_11d.py` |

The 11D report (skill_alignment, behavioral_fit, cultural_fit, etc.) is shown to **recruiters evaluating candidates only** — never to job seekers browsing jobs.

---

## UI Architecture (`ui/index.html`)

Single HTML file (~3500 lines). Vanilla JS + CSS — no framework.

Key functions:
| Function | Purpose |
|----------|---------|
| `showPage(id)` | SPA routing |
| `renderJobs()` | Starity-design job cards with dark navy match badge |
| `_triggerPersonScrape()` | Calls scrape-for-person after onboarding |
| `_runJobMatch(idx)` | Per-card Brain analysis → alignment panel |
| `_recordJobInteraction(idx, action)` | Logs save/apply/dismiss to episodic memory |
| `openJobDetail(idx)` | Full job modal with alignment breakdown |
| `goOb2()` | Saves target role + salary expectation from onboarding |

Data flow:
```
Onboarding (target role, locations, salary) → localStorage (jg_prefs)
    → _triggerPersonScrape() → /jobs/scrape-for-person
    → semantic memory + pipeline → discovered_jobs
    → loadJobs() → renderJobs()
```

---

## Database Tables (Postgres)

| Table | Purpose |
|-------|---------|
| `discovered_jobs` | All scraped + scored jobs |
| `episodic_memory` | Append-only career event log |
| `semantic_memory` | Structured career facts per person |
| `behavioral_memory` | Inferred psychological traits (consent-gated) |
| `consent_records` | Consent per person per purpose |
| `event_log` | Immutable audit trail (7-year retention) |
| `job_search_configs` | Search query templates |

---

## Infrastructure (`docker-compose.yml`)

| Service | Port | Notes |
|---------|------|-------|
| `brain_api` | 8000 | Agent orchestrator |
| `career_dna_service` | 8001 | Resume, jobs, memory APIs |
| `postgres` | internal | Not exposed externally |
| `redis` | internal | Auth-required |
| `neo4j` | internal | Career trajectory graph |
| `ui` | 3456 | Static SPA server |
