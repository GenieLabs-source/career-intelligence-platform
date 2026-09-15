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

## Resume Ingestion Pipeline (`career_dna_service/ingestion/resume_pipeline.py`)

```
PDF/DOCX ──► text ──► LLM extraction (AI_MODEL_EXTRACTION) ──► provenance gate
                       │  With AI_MODEL_EXTRACTION_REASONING set to a different
                       │  slug, the read splits into two calls over the same text:
                       │  experience, achievements and skills on that model,
                       │  education, certifications and the residue on the first.
                                                                     │
                                          quarantine unsupported records ◄┘
                                                                     │
                                                  completeness gate ─┴─► graph / Postgres
```

**Extraction** asks the model for a `resume_extraction.v2` JSON document.
Output is roughly **1.7–2.3 tokens per input character** (measured 1.90 and
2.03 on a dense two-page CV), so the request budget is bought per character:
`chars × 4.0`, floor 8,000, cap 80,000, then clamped to the configured model's
real output ceiling (`_MODEL_MAX_OUTPUT_TOKENS`). A budget the provider refuses
is not a generous ceiling — it is an invalid request that fails the resume
before it is read. The cap is a runaway guard, not a quality setting.

Practical capacity at ~2 output tokens/char, in **extracted** characters
(a design-tool PDF can extract at ~6,500 chars/page against ~3,500 visible,
because its text layer carries content twice):

| Extraction model | Output cap | Max resume | Dense PDF | Typical PDF |
|---|---|---|---|---|
| `claude-haiku-4.5` | 64,000 | ~31,500 chars | ~5 pages | ~9 pages |
| `claude-sonnet-5` (current) | 128,000 → our cap 80,000 | ~39,400 chars | ~6 pages | ~11 pages |

**Provenance gate** (`validation/cv_correlation.py`) checks every material
claim against the source text. Numbers are compared by value, and a figure
written with a magnitude suffix is read at full size — `$600K`, `30Mn+`,
`2 lakh` — so an extraction that writes `600000` for `$600K` is supported,
not hallucinated. Only unambiguous multi-letter suffixes may follow a space;
single letters must touch the digits, so `Apr 2014 Bachelor` never reads its
"B" as billions and `B2B` / `n8n` are never quantities.

**Quarantine** drops records the gate could not ground and re-runs the gate
to a fixed point. It is meant to drop a bad record, never the document: when
dropping would leave nothing material it records what it removed
(`quarantine_reverted`, `preserved_unverified`) rather than restoring it —
restored records would walk into canonicalisation and the graph, which is the
one thing quarantine exists to prevent.

**Failure reasons and what they actually mean** (from `resume_ingest_spend`
log lines):

| `reason` | Meaning |
|---|---|
| `extraction_truncated` | model hit the output budget (`finish_reason=length`) |
| `extraction_parse_failed` | response was not JSON |
| `incomplete_resume_extraction` | completeness gate saw too few records — usually because quarantine emptied a metric-dense CV |
| `unsupported_resume_claims` | claims failed provenance after recheck |
| `ai_provider_credentials_rejected` | the LLM provider refused the call — see OpenRouter note below |

## Voice Pipeline

```
browser ──(WS)──► ElevenLabs ──► voice-agent /v1/chat/completions ──► brain-api ──► OpenRouter
   ▲                  │                (bridge; X-Coach-Secret,
   └── mint session ──┘                 session_token → person)
       brain-api → voice-agent /voice/session/start
```

- The browser needs `script-src` to allow `blob:` — the ElevenLabs client
  loads its two AudioWorklets (`rawAudioProcessor`, `audioConcatProcessor`)
  from blob URLs, and Chrome governs worklet modules under `script-src`, not
  `worker-src`. Set in the CloudFront response-headers policy
  (`iac/cloudfront.tf`). Without it voice fails with *"Failed to load the …
  worklet module"* and no CSP violation event fires.
- Session tokens live in Valkey (cluster mode — see the API reference for the
  `CROSSSLOT` constraint).
- The bridge must answer within ElevenLabs' cascade timeout; at ~12 s
  time-to-first-token it currently does not.

## LLM Provider (OpenRouter)

All model calls go through OpenRouter (`AI_PROVIDER=openrouter`); model slugs
are namespaced (`anthropic/claude-sonnet-5`). A native `AnthropicProvider`
also exists in `ai_gateway/providers.py` and takes bare slugs
(`claude-sonnet-5`, `claude-haiku-4-5`).

Two traps:

1. **`/ready` stays green with an empty balance.** It reports
   `llm_provider_configured: true` whether or not the account is funded. An
   exhausted balance fails every LLM call with `402 Payment Required` while
   every health check passes. Diagnose with
   `aws logs filter-log-events --log-group-name /ecs/starity-production/career-dna --filter-pattern '402'`.
2. **OpenRouter gates on the *reserved* `max_tokens`, not on usage.** The 402
   text is literal: *"You requested up to 43680 tokens, but can only afford
   3098."* A generous extraction budget therefore fails on a thin balance even
   though the actual spend would have been a fraction of it.

Every model slug in use must have an entry in `ai_model_pricing`
(`terraform.tfvars`) — cost accounting reads that map, and an unknown slug
yields `cost_usd=unknown cost_complete=False`.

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
