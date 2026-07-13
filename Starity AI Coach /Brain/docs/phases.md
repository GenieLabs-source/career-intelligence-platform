# Build Phases

Detailed per-task tracking lives in `docs/ROADMAP.md`.
This file is a concise implementation summary — what's done, what's actually in the code, what's next.

---

## Phase 1 — Skeleton ✅ (2026-06-10)

**Goal:** `docker-compose up` starts the full stack. `POST /brain/invoke` returns a structured response end-to-end.

### Done
- `docker-compose.yml` — 5 services, root build context, health-check dependency chain
- `POST /brain/invoke` — 6-step pipeline: classify → threshold → coordinate → audit → (block) → synthesize
- `GET /health` on both services
- `REQUEST_REGISTRY` — 8 request types: `career_map`, `skill_gap`, `job_match`, `offer_evaluation`, `mentor_session`, `resume_tailor`, `behavioral_profile`, `retention_predict`
- Decision Engine with Haiku fallback classifier for unknown types
- Agent Coordinator — shallow (sequential) + deep (`asyncio.gather` workers) strategies
- Confidence Controller — HIGH_STAKES threshold 0.80, standard 0.65
- Planner agent (triage/Haiku) — live, 1 canonical + 1 adversarial eval case
- Mentor agent (frontier/Opus) — live, ask-before-advising, no eval suite yet
- StubAgent — all 7 other agents return stub outputs, full pipeline still runs
- Auditor Phase 1 — confidence check + reasoning trace check + Haiku hallucination detection
- Synthesis Engine — Sonnet 4.6, 4 explanation modes, explanations generated alongside (never retrofitted)
- Pydantic models: `OrchestratorRequest/Response`, `Explanation`, `AuditReport`, `CheckResult`, `Annotation`
- Dataclass models: `AgentInput/Output`, `TokenUsage`, `AgentBudget`, `Step`, `Citation`, `MemoryHandle`, `AgentProtocol`
- Career DNA Service — all 7 endpoints
- Trajectory query — Layer 1 exact match + Layer 3 structural fallback (Layer 2 vector deferred to Phase 4)
- Skill gap query — Appendix D.2 implementation
- Resume ingestion pipeline — Haiku extraction → confidence gate → graph writes (work history + skills only)
- Neo4j schema — 5 constraints, 7 lookup indexes, 3 vector indexes (1536-dim cosine)
- PostgreSQL schema — event_log, episodic_memory, semantic_memory, behavioral_memory, consent_records (hypertables)
- Memory layer — episodic, semantic, behavioral (consent gate in `_require_consent()`)
- Docs — CORE, ROADMAP, ADRs (001–003), dev-log, agent-log, api-log, mistakes log

### Known gaps carried into Phase 2
- Education + achievement nodes not written by resume pipeline (extracted but dropped)
- No O*NET taxonomy seed — canonical skill IDs come from LLM inference only
- Episodic memory not wired into `/brain/invoke` — no turn writes on invoke
- Career DNA context is a stub string in agent prompts — real injection is Phase 3
- Mentor `insights_discovered` not persisted to semantic memory

---

## Phase 2 — Resume Pipeline ⬜ (Week 3–4)

**Goal:** Upload a real résumé → Career DNA fully populated → profile readable via API.

- [ ] O*NET seed taxonomy load (CSV → ~1000 Skill nodes in Neo4j)
- [ ] Skill canonicalization: string → canonical_id with confidence scoring against taxonomy
- [ ] Education node writes (Institution, Degree, field edges)
- [ ] Achievement node writes with metric extraction (metric_type, metric_value)
- [ ] Full `ResumeExtractionResult` validation contract
- [ ] Confidence propagation on all extracted properties
- [ ] End-to-end test: résumé text → graph populated → `GET /career-dna/{id}` returns full profile

---

## Phase 3 — First Real Agents ⬜ (Week 5–6)

**Goal:** Research + Execution agents live. Episodic memory wired. Career DNA context injected.

- [ ] Research agent (Sonnet — reasoning tier)
- [ ] Execution agent (Sonnet)
- [ ] Career DNA context injection into agent prompts (replace stub string)
- [ ] Session memory: write episodic turns before/after each `/brain/invoke`
- [ ] Mentor `insights_discovered` → semantic memory persistence
- [ ] Conversation history sliding window for long Mentor sessions
- [ ] Discovery conversation pipeline (`discovery_pipeline.py`)
- [ ] Planner eval suite wired to test runner

---

## Phase 4 — Trajectory + Performance ⬜ (Week 7–8)

**Goal:** Career Map live. p50 ≤ 200ms on trajectory queries with 10k nodes.

- [ ] OpenAI embedding generation for Role nodes on ingest (1536-dim, text-embedding-3-large)
- [ ] Trajectory query Layer 2: vector cosine similarity ≥0.85 threshold
- [ ] Redis caching: 24hr TTL for top-1000 trajectory pairs
- [ ] Performance benchmark on synthetic 10k-node dataset
- [ ] Career Map request type live end-to-end

---

## Phase 5 — Full Auditor + Synthesis ⬜ (Week 9–10)

**Goal:** All 5 Auditor checks live. Drilldown and disclosure explanation modes.

- [ ] Bias detection: Fairlearn + BERT + LLM check
- [ ] Ethical gate: OPA policy evaluation + LLM reasoning
- [ ] Contradiction detection across agent outputs
- [ ] Synthesis Engine: drilldown + disclosure modes
- [ ] Critic agent (Sonnet)
- [ ] Simulation agent (Sonnet)

---

## Phase 6 — Behavioral + Predictions ⬜ (Week 11–12)

**Goal:** Behavioral signal pipeline live. Retention and offer prediction end-to-end.

- [ ] Behavioral signal pipeline (event-driven, 15-min batch)
- [ ] Outcome ingestion + prediction recalibration trigger
- [ ] Privacy Mediator: consent checks enforced at query time
- [ ] Behavioral Intelligence agent
- [ ] Prediction agent
- [ ] Career Forecasting agent
- [ ] Retention prediction end-to-end
- [ ] Offer acceptance prediction end-to-end
