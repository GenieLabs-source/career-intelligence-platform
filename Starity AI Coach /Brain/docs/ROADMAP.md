# Roadmap

## Status Legend
- ✅ Done
- 🔄 In progress
- ⬜ Not started

---

## Phase 1 — Skeleton ✅
**Goal:** `docker-compose up` starts the full stack. `POST /brain/invoke` returns a structured response end-to-end.

| Task | Status |
|---|---|
| `docker-compose.yml` — 5-service stack (Neo4j, PG, Redis, brain_api, career_dna_service) | ✅ 2026-06-10 |
| Core Pydantic models: `OrchestratorRequest/Response`, `AgentInput/Output`, `AuditReport` | ✅ 2026-06-10 |
| `POST /brain/invoke` pipeline (Decision Engine → Coordinator → Auditor → Synthesis) | ✅ 2026-06-10 |
| Neo4j schema: constraints + lookup indexes + vector indexes | ✅ 2026-06-10 |
| PostgreSQL schema: event_log, episodic, semantic, behavioral, consent tables | ✅ 2026-06-10 |
| Career DNA Service — all 7 endpoints | ✅ 2026-06-10 |
| Resume ingestion pipeline (Haiku extraction → confidence gate → graph write) | ✅ 2026-06-10 |
| Planner agent (triage tier, Haiku) | ✅ 2026-06-10 |
| Mentor agent (frontier tier, Opus) | ✅ 2026-06-10 |
| Auditor: confidence validation + reasoning trace check | ✅ 2026-06-10 |
| Synthesis Engine: inline explanation mode | ✅ 2026-06-10 |
| Memory layer: episodic, semantic, behavioral (consent-gated) | ✅ 2026-06-10 |
| Docs: CORE, ROADMAP, ADRs, dev-log, agent-log, api-log | ✅ 2026-06-10 |

---

## Phase 2 — Resume Pipeline ✅
**Goal:** Upload a real résumé → Career DNA graph populated → profile readable via API.

| Task | Status |
|---|---|
| Canonical skill taxonomy (150+ skills, 3-layer canonicalization) | ✅ 2026-06-10 |
| Skill canonicalization: exact alias → fuzzy (0.82) → Haiku LLM, reject < 0.80 | ✅ 2026-06-10 |
| Education node writes (Institution, Degree, FROM_INSTITUTION edge) | ✅ 2026-06-10 |
| Achievement node writes (HAS_ACHIEVEMENT edge with metric extraction) | ✅ 2026-06-10 |
| Certification node writes | ✅ 2026-06-10 |
| Confidence propagation on all extracted properties | ✅ 2026-06-10 |
| `canonicalize_batch` with asyncio.gather for parallel processing | ✅ 2026-06-10 |

---

## Phase 3 — First Real Agents ✅
**Goal:** Research + Execution agents live. Career DNA context injected into all agents.

| Task | Status |
|---|---|
| Research agent — real Anthropic tool_use agentic loop (max 6 iter) | ✅ 2026-06-10 |
| Execution agent (resume_bullets, cover_letter, action_plan, skill_plan) | ✅ 2026-06-10 |
| Career DNA context injection — coordinator fetches + injects summary | ✅ 2026-06-10 |
| Mentor Agent wired to Career DNA context | ✅ 2026-06-10 |
| Episodic memory: write invoke_start + invoke_complete turns per request | ✅ 2026-06-10 |
| All 9 agents registered (no stubs) | ✅ 2026-06-10 |

---

## Phase 4 — Trajectory + Performance ✅
**Goal:** Career Map live. Cached trajectory queries. Embedding-powered similarity search.

| Task | Status |
|---|---|
| OpenAI embedding generation for Role/Skill/Person nodes | ✅ 2026-06-10 |
| Trajectory query Layer 2: vector cosine similarity (≥0.85 threshold) | ✅ 2026-06-10 |
| Redis caching: trajectory 24hr, skill_gap 1hr, career_dna 5min | ✅ 2026-06-10 |
| Cache wired into career_dna_service endpoints | ✅ 2026-06-10 |
| Cache invalidation on ingest + tombstone | ✅ 2026-06-10 |
| Embedding generation triggered (fire-and-forget) after resume ingest | ✅ 2026-06-10 |

---

## Phase 5 — Full Auditor + Synthesis ✅
**Goal:** All 5 Auditor checks live. Four explanation modes. Critic + Simulation agents.

| Task | Status |
|---|---|
| Hallucination detection (Haiku LLM check against citations) | ✅ 2026-06-10 |
| Bias detection (keyword gate + Haiku LLM, high-stakes always checked) | ✅ 2026-06-10 |
| Contradiction detection (reasoning trace vs result) | ✅ 2026-06-10 |
| Synthesis Engine: drilldown + disclosure + audit modes | ✅ 2026-06-10 |
| Surface-aware mode selection (extension → inline, recruiter → audit) | ✅ 2026-06-10 |
| Critic agent (Sonnet — endorses/flags/rejects agent outputs) | ✅ 2026-06-10 |
| Simulation agent (what-if career scenarios with probabilities) | ✅ 2026-06-10 |

---

## Phase 6 — Behavioral + Predictions ✅
**Goal:** Behavioral signal pipeline live. Retention and offer prediction. Privacy enforced.

| Task | Status |
|---|---|
| Behavioral signal ingestion pipeline (Haiku inference, confidence gate 0.6) | ✅ 2026-06-10 |
| Privacy Mediator: consent checks enforced at every behavioral read/write | ✅ 2026-06-10 |
| Consent grant/revoke/list endpoints | ✅ 2026-06-10 |
| PostgreSQL schema updated: attribute_key/attribute_value + purpose/granted fields | ✅ 2026-06-10 |
| Behavioral Intelligence agent (consent-gated profile read + write) | ✅ 2026-06-10 |
| Prediction agent (retention, offer_acceptance, promotion, transition) | ✅ 2026-06-10 |
| Career Forecasting agent (3–5 year trajectory, milestone forecast) | ✅ 2026-06-10 |
| Demo script: end-to-end ingest → 3x brain invocations | ✅ 2026-06-10 |

---

## Demo Run — Infrastructure Fixes ✅
**Goal:** `docker compose up && python3 scripts/demo.py` runs without error.

| Task | Status |
|---|---|
| TimescaleDB composite PK fix (`event_log`, `episodic_memory`) | ✅ 2026-06-10 |
| Fix `await get_driver()` → `get_driver()` (not a coroutine) | ✅ 2026-06-10 |
| Fix Docker healthchecks: `curl` → Python `urllib.request` | ✅ 2026-06-10 |
| Fix cross-service import: `brain_api.cache` → `career_dna_service/cache.py` | ✅ 2026-06-10 |
| Add `REDIS_URL`, `POSTGRES_*` env vars to `career_dna_service` in docker-compose | ✅ 2026-06-10 |
| Add `redis[asyncio]` to `career_dna_service/requirements.txt` | ✅ 2026-06-10 |
| All 5 Docker services healthy simultaneously | ✅ 2026-06-10 |
| Pipeline reaches Anthropic API call (401 with placeholder key = confirmed working) | ✅ 2026-06-10 |
| **Full demo with real LLM output** | ⬜ Needs real `ANTHROPIC_API_KEY` |
