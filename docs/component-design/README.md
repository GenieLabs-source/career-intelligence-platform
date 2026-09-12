# Job Genie Component Design README

## Component Flow Diagram

```mermaid
flowchart TD
    ui["ui/index.html<br/>vanilla SPA"] --> auth["Google Identity Services<br/>server-verified signed session"]
    ui --> seeker["Seeker onboarding, resume, jobs, Brain chat"]
    ui --> recruiter["Recruiter dashboard, JD workflow, shortlist"]

    seeker --> dna_api["career_dna_service/main.py"]
    seeker --> brain_main["brain_api/main.py"]
    recruiter --> dna_api
    recruiter --> brain_main
    auth --> brain_auth["brain_api/auth.py"]
    brain_auth --> authn["authn/session.py<br/>authn/middleware.py"]
    authn --> dna_api
    authn --> brain_main

    brain_main --> models["brain_api/models/*<br/>Pydantic contracts"]
    brain_main --> decision["DecisionEngine"]
    brain_main --> coordinator["AgentCoordinator"]
    decision --> coordinator
    coordinator --> registry["AGENT_REGISTRY"]
    coordinator --> agents["brain_api/agents/*"]
    coordinator --> career_context["career_context.merge_career_dna_summary"]
    agents --> auditor["Auditor"]
    auditor --> synth["SynthesisEngine"]
    agents --> ai_gateway["ai_gateway<br/>task routing and provider adapters"]
    auditor --> ai_gateway
    synth --> ai_gateway

    dna_api --> resume["ingestion/resume_pipeline.py"]
    dna_api --> file_parser["ingestion/file_parser.py"]
    dna_api --> graph_queries["graph/queries/*"]
    dna_api --> job_api["job_scraper/api.py"]
    job_api --> run_scrape["job_scraper/run_scrape.py"]
    run_scrape --> scraper["scraper.py / parser.py / scorer.py"]
    run_scrape --> job_storage["job_scraper/storage.py"]
    resume --> ai_gateway
    ai_gateway --> ai_provider["Configured generation provider"]
    dna_api --> embedding_gateway["Embedding gateway"]
    embedding_gateway --> embedding_provider["Configured embedding provider"]

    resume --> neo4j["Neo4j graph"]
    graph_queries --> neo4j
    job_storage --> postgres["Postgres"]
    brain_main --> postgres
    dna_api --> postgres
    memory["memory/semantic.py<br/>memory/episodic.py<br/>memory/behavioral.py"] --> postgres
```

## Brain Invoke Sequence

```mermaid
sequenceDiagram
    autonumber
    participant Client as UI or service client
    participant API as brain_api/main.py
    participant Decision as DecisionEngine
    participant Coord as AgentCoordinator
    participant DNA as Career DNA Service
    participant Agent as Brain Agent
    participant Audit as Auditor
    participant Synth as SynthesisEngine
    participant PG as Postgres

    Client->>API: POST /brain/invoke
    API->>Decision: classify(request_type, payload, brain)
    Decision-->>API: agents, strategy, SLA tier
    API->>PG: background invoke_start event
    API->>Coord: run(agents, strategy, goal, payload, budget)
    Coord->>DNA: GET /career-dna/{person_id}
    DNA-->>Coord: roles and skills or "no DNA"
    Coord->>Agent: execute(AgentInput, prior_outputs)
    Agent-->>Coord: AgentOutput with result, confidence, trace, tokens
    Coord-->>API: ensemble result
    API->>Audit: check(agent_output, request_type, person_id)
    Audit-->>API: pass, annotate, downgrade, or block
    API->>Synth: synthesize(result, trace, citations, audit)
    Synth-->>API: user response and explanation
    API->>PG: background invoke_complete event
    API-->>Client: OrchestratorResponse
```

## Low-Level Design

This document describes component internals at the file/module level. For the high-level system view, see `docs/architecture/README.md`.

### Frontend SPA

| Area | Primary code | Design notes |
| --- | --- | --- |
| API client | `JobGenieAPI` in `ui/api-client.js` | Owns Brain/Career-DNA base URLs, credentials, and session CSRF headers; feature code makes no direct `fetch` calls |
| Routing | `showPage(id)`, `chk()` | Single-page navigation with hash/role-aware session restoration |
| Authentication | `_bootstrapAuthentication`, `_renderGoogleSignInButton`, `handleGoogleCredential`, `signOutUser` | Official GIS button, backend credential exchange, server identity, CSRF, restore, logout |
| Seeker onboarding | `initOb1`, `goOb2`, `skipResume`, `_triggerPersonScrape` | Saves target role, location, job type, salary preferences; triggers job discovery |
| Resume upload | `setResumeFile`, `_uploadResumeBackground`, `obSubmitResume` | Sends multipart upload to Career DNA, refreshes profile summary when available |
| Job cards | `loadJobs`, `renderJobs`, `openJobDetail`, `_runJobMatch`, `_recordJobInteraction` | Lists discovered jobs, opens modal, calls Brain for AI match, logs actions |
| Recruiter portal | `loadRecruiterData`, `renderJDs`, `brainShortlist`, `brainRewriteJD`, approval functions | Manages JD creation, approval, AI rewrite, shortlist generation |
| Brain chat | `sendBrain`, `renderBrainConversation` | Multi-turn Mentor sessions retain a stable session ID and the last 20 user/assistant turns per person |
| Interview coaching | `startInterviewPrep`, `sendIPAnswer` | Sends role, interview type, Career DNA, exact question, and exact answer to audited AI paths |
| Career roadmap | `generateRoadmap` | Displays AI career path, salary intelligence, and alternate paths instead of discarding paid results |

The UI is intentionally framework-free: HTML, CSS, and vanilla JavaScript in
one file. UI preferences and role choice remain in localStorage, but
authentication does not: authority comes from the HttpOnly signed cookie and
the server-returned `person_id`. The product sign-in page offers Google and a
real email/password form; both post through `StarityAPI` and receive the same
server session. The old localStorage-only demo login is hidden unless
`AUTH_ALLOW_DEMO_LOGIN=true` and authentication is not required.

### Authentication

Primary files: `brain_api/auth.py`, `authn/session.py`,
`authn/middleware.py`, `brain_api/internal_api.py`, `ui/api-client.js`

1. `GET /auth/config` returns the public Google client ID and a short-lived
   login CSRF value while setting its matching HttpOnly cookie.
2. Google Identity Services returns an ID credential to
   `handleGoogleCredential`; the browser forwards it without decoding it.
3. Brain uses `google.oauth2.id_token.verify_oauth2_token`, then validates
   issuer, audience, verified email, immutable subject, and optional Workspace
   hosted-domain allowlist.
4. `auth_accounts` upserts account metadata by `(provider, provider_subject)`.
   A UUID5 derived from Google `sub` supplies a repeatable internal `person_id`.
5. Brain signs the session payload with HMAC-SHA256 and returns it as an
   HttpOnly, SameSite=Lax cookie. The response body contains only display-safe
   user fields and the CSRF token needed by the SPA.
6. `SessionAuthMiddleware` validates expiry and signature on both APIs, checks
   CSRF on unsafe methods, and rejects unauthenticated traffic when
   `AUTH_REQUIRED=true`.
7. `require_person_access` prevents a valid user from replacing a path, query,
   form, or body `person_id` with another account ID.
8. Brain's internal Career DNA clients use a backend-only token derived from
   the shared session secret. It bypasses browser CSRF but is never exposed by
   configuration or health responses. Nginx strips the corresponding header
   from public browser proxy requests.
9. `brain_api/internal_api.py` is the only Brain module that creates an HTTP
   client for Career DNA. Named methods centrally define service URLs, endpoint
   paths, authentication, path encoding, and request timeouts.

Google identity and candidate ownership are enforced here. The UI's
job-seeker/recruiter/coach choice is presentation state, not an RBAC grant;
privileged production roles need a separate server-managed organization and
authorization model.

### Brain API

Primary file: `brain_api/main.py`

| Endpoint group | Methods | Responsibility |
| --- | --- | --- |
| Health | `GET /health` | Reports service status, active provider, configuration state, and non-secret model IDs |
| Brain invoke | `POST /brain/invoke` | Unified AI orchestration contract for candidate and recruiter surfaces |
| Workspaces | `/brain/workspace/*` | Creates and advances guided career workspaces |
| Recruiter Brain | `/recruiter/brain/invoke`, `/recruiter/jd/*` | JD analysis, candidate evaluation, shortlist, interview questions, approval flow |
| Candidate tools | `/candidate/*` | Resume optimization, career intelligence, batch job matching, archetype, benchmarks |

Some recruiter and workspace features use in-memory stores in the current local implementation. These are suitable for a demo service, but should be externalized before multi-worker or production deployment.

#### Brain Invoke Internals

1. `OrchestratorRequest` is validated by Pydantic models in `brain_api/models/orchestrator.py`.
2. `DecisionEngine.classify` maps `request_type` to an agent list and strategy using `REQUEST_REGISTRY`.
3. `ConfidenceController` chooses a confidence threshold for the request type.
4. `_write_episodic_turn_bg` records `invoke_start` in Postgres without blocking the request.
5. `AgentCoordinator.run` fetches Career DNA context, merges caller-supplied summaries, and executes agents.
6. `Auditor.check` blocks, annotates, downgrades, or passes the result.
7. `SynthesisEngine.synthesize` produces the final result and explanation object.
8. `_write_episodic_turn_bg` records `invoke_complete`.
9. The API returns `OrchestratorResponse` with confidence, audit, trace ID, agents, token/cost metadata, warnings, and errors.

#### Agent Coordination

Primary files: `brain_api/orchestrator/decision_engine.py`, `brain_api/orchestrator/agent_coordinator.py`, `brain_api/agents/registry.py`, `brain_api/agents/base.py`

| Concept | Low-level behavior |
| --- | --- |
| Request registry | Maps request types such as `job_match`, `job_discover`, `interview_prep`, `salary_intelligence`, and `resume_tailor` to agents |
| Shallow strategy | Runs selected agents sequentially and returns the last output |
| Deep strategy | Runs planner first, worker agents in parallel, then critic |
| Career context | Fetches `/career-dna/{person_id}` and merges it with explicit `career_dna_summary` |
| Agent budget | Maps agent tiers to cost ceilings and latency limits |
| Agent failure | Returns structured `agent_failed` output with zero confidence instead of fabricating a weak result |
| Missing agent | Uses `StubAgent` so orchestration remains functional while clearly warning that the agent is not implemented |

#### Agent Registry

The current registry includes:

| Agent key | Purpose |
| --- | --- |
| `planner`, `critic`, `research`, `execution` | General planning, review, research, and task execution |
| `mentor`, `career_forecasting`, `prediction`, `simulation` | Candidate career guidance and forecasting |
| `behavioral_intelligence` | Consent-aware behavioral reasoning |
| `job_match_11d` | AI-backed candidate-to-job evaluation |
| `job_query_generator` | AI-generated job search query strategy |
| `bullet_improver`, `achievement_verifier` | Resume and achievement quality tasks |
| `salary_intelligence`, `interview_prep_agent`, `alternate_path_agent`, `rejection_analysis_agent` | Candidate workflow intelligence |

### Career DNA Service

Primary file: `career_dna_service/main.py`

| Endpoint group | Methods | Responsibility |
| --- | --- | --- |
| Health | `GET /health` | Service readiness |
| Profile | `GET /career-dna/{person_id}`, `/profile`, `/narrative` | Graph-backed profile and AI-ready narrative |
| Graph intelligence | `/trajectory`, `/skill-gap`, `/tracker` | Career paths, skill gaps, application tracker |
| Resume ingestion | `/career-dna/ingest/resume`, `/reserve`, `/upload` | Ordered text and file-based resume ingestion |
| Discovery chat | `/career-dna/discovery/*` | Career discovery session lifecycle |
| Outcomes and proof | `/outcomes`, `/proof/*`, `/platforms/*` | Application outcomes and proof-of-work ingestion |
| Referrals | `/referrals/*` | Candidate discovery and referral recording |
| Company and shortlist | `/company/*`, `/jd/{jd_id}/shortlist` | Company metadata, hiring process, shortlist persistence |
| Privacy | `DELETE /career-dna/{person_id}` | GDPR-style tombstone |

#### Resume Ingestion Pipeline

Primary files: `career_dna_service/ingestion/resume_pipeline.py`, `file_parser.py`, `canonicalizer.py`

1. The UI obtains a server-issued, person-scoped upload order when a file is selected; the same-tab reservation queue and server order also coordinate other tabs and devices.
2. Upload endpoint validates file size and MIME type.
3. `file_parser` extracts text from PDF, DOCX, or TXT.
4. `resume_pipeline.ingest_resume` asks the shared AI gateway for the configured extraction model using a strict JSON schema.
5. The gateway normalizes the provider response and extracts JSON from plain text, code fences, or surrounding prose.
6. Person-owned resume records use stable source identities and are upserted, so a changed upload updates matching roles, achievements, degrees, and evidence instead of versioning the whole subgraph by file fingerprint.
7. Skills, employers, institutions, and certifications remain shared taxonomy nodes; person-to-taxonomy resume relationships are updated in place.
8. The same Neo4j transaction records the accepted upload order and fingerprint, then prunes stale resume-owned records and old `ResumeSource` snapshots.
9. Snapshot reuse is decided while holding the person ingestion guard; a queued repeat cannot act on a snapshot that another upload has already replaced.
10. Markerless UUID-shaped v1 Role/Degree/Achievement records and certification-only v1 associations are identified during upgrade and removed by the same atomic stale-fact cleanup, while shared taxonomy nodes and other owners remain intact.
11. The commit path rechecks both upload order and same-fingerprint snapshots under the cross-process person guard. A lower order or an equal order with different content cannot overwrite the current graph.
12. Browser file selections are bound to the selecting account and queued for upload, while profile and Insights refreshes run independently with account, request-generation, cancellation, and timeout protection. Pending and committed filenames are stored separately; committed filename updates only advance by server upload order, and successful commits notify other open tabs for the same person to refresh the winning profile and filename.
13. The full file fingerprint remains on current nodes and relationships for provenance and exact replay detection, not as their graph identity.
14. An identical re-upload reuses the validated extraction, advances its accepted order, performs stale-data cleanup, and does not call the extraction model again.
15. Low-confidence or unmapped facts remain preserved in additional evidence or the review queue; cache invalidation and embedding refresh follow only a committed graph update.
16. A changed snapshot clears mutable person and role vectors in its graph transaction. After the provider returns, replacement embedding writes acquire the same cross-process person guard, recheck the committed fingerprint and upload order, and store all vectors before releasing the guard.

#### Graph Query Layer

Primary files: `career_dna_service/graph/neo4j_client.py`, `career_dna_service/graph/queries/*`

| Query module | Responsibility |
| --- | --- |
| `profile.py` | Full profile and Career DNA narrative |
| `trajectory.py` | Comparable career paths and transition confidence |
| `skill_gap.py` | Missing or below-threshold skills for a target role |
| `application_tracker.py` | Application tracker, timeline, funnel stats |
| `referrals.py` | Candidate lookup and referral recording |
| `company.py` | Company metadata, culture, departments, compensation bands, hiring process |

Graph endpoints return `503` when Neo4j is unavailable so callers can show an operational state rather than an incorrect answer.

### Job Discovery

Primary files: `career_dna_service/job_scraper/api.py`, `run_scrape.py`, `scraper.py`, `parser.py`, `scorer.py`, `storage.py`

| Step | Module | Low-level behavior |
| --- | --- | --- |
| Trigger | `api.py` | `/jobs/scrape-for-person` accepts onboarding details and schedules background discovery |
| Memory update | `api.py`, `memory/semantic.py`, `memory/episodic.py` | Persists target role, location, salary, and job preferences before scraping |
| AI query generation | `run_scrape._brain_generate_queries` | Calls Brain `request_type=job_discover` for LLM-generated search queries |
| Deterministic fallback | `run_scrape._build_search_queries` | Builds role, skill, location, and remote queries if AI query generation fails |
| Search | `scraper.py` | Uses SerpAPI Google Jobs and optional AI/demo generation depending on configuration |
| Parse and enrich | `parser.py`, `contact_extractor.py` | Normalizes job result fields and extracts contact signals |
| Pre-rank | `run_scrape._score_job_for_seeker`, `scorer.py` | Local title, skill, experience, location, salary pre-rank for immediate usability |
| Persist | `storage.py` | Upserts `discovered_jobs`, seeds `job_search_configs`, exposes stats and lists |
| User action memory | `api.py` | `/jobs/interaction` writes saved/applied/dismissed/viewed events |

The product distinction is that local scoring is only a pre-rank or fallback. The user-facing recommendation should prefer Brain's AI result from `job_match_11d` when the provider is configured.

### Memory Layer

Primary files: `memory/semantic.py`, `memory/episodic.py`, `memory/behavioral.py`

| Layer | Persistence | Low-level contract |
| --- | --- | --- |
| Semantic memory | `semantic_memory` | `upsert_fact`, `upsert_many`, `get_facts`, `get_career_dna`; higher confidence wins on conflict |
| Episodic memory | `episodic_memory` | `write_event`, `get_recent_events`, `get_session_events`, `get_job_interactions`; append-only event semantics |
| Behavioral memory | `behavioral_memory`, `consent_records` | `grant_consent`, `revoke_consent`, `get_profile`, `upsert_attribute`; read/write blocked without consent |

The memory modules normalize `postgresql+asyncpg://` DSNs to `postgresql://` for `asyncpg` compatibility.

### Data Model Details

#### Postgres Tables

| Table | Important fields | Notes |
| --- | --- | --- |
| `semantic_memory` | `person_id`, `fact_type`, `fact_key`, `fact_value`, `confidence`, `source` | Unique on `(person_id, fact_type, fact_key)` |
| `episodic_memory` | `person_id`, `session_id`, `surface`, `turn_type`, `content`, `trace_id`, `source` | Append-only, time-indexed |
| `behavioral_memory` | `person_id`, `attribute_key`, `attribute_value`, `confidence`, `source` | Consent-gated |
| `consent_records` | `person_id`, `purpose`, `granted`, `scope`, `granted_at`, `revoked_at` | Controls sensitive behavior features |
| `event_log` | `operation`, `target_type`, `target_id`, `old_value`, `new_value`, `confidence` | Immutable audit trail |
| `job_search_configs` | `query`, `source`, `enabled` | Seeds default search configs when empty |
| `discovered_jobs` | `job_key`, `title`, `company`, `url`, `match_score`, `match_source`, `top_reasons` | Unique `job_key`, updated on conflict |
| `auth_accounts` | `provider`, `provider_subject`, `person_id`, `email`, `display_name`, `last_login_at` | Google subject is the authority; `person_id` is unique and stable |

#### Neo4j Graph Concepts

| Node or relationship | Produced by | Used by |
| --- | --- | --- |
| `Person` | Resume ingestion, profile APIs | All graph-backed profile queries |
| `Role`, `Employer`, `HELD_ROLE`, `AT_EMPLOYER` | Resume ingestion | Narrative, trajectory, recruiter evaluation |
| `Skill`, `HAS_SKILL` | Resume ingestion and canonicalization | Skill gap, referral match, job match context |
| `Achievement`, `HAS_ACHIEVEMENT` | Resume ingestion | Proof, narrative, achievement verification |
| `Degree`, `Institution`, `EARNED_DEGREE` | Resume ingestion | Profile completeness and narrative |
| Application/referral/company graph entities | Outcome, referral, and company APIs | Tracker, shortlist, company analytics |

### Error Handling And Degraded States

| Component | Degraded behavior |
| --- | --- |
| Brain agent | Catches exceptions and returns `agent_failed` with warnings and zero confidence |
| Brain auditor | Blocks unsafe output; provider outages produce an explicit `annotate` verdict rather than a false pass |
| Resume ingestion | Returns `422` for extraction errors or missing AI provider |
| File upload | Returns `413` for oversized files, `415` for unsupported formats, `422` for invalid extracted text |
| Graph reads | Return `503` when Neo4j is unavailable |
| Job interaction logging | Logs non-fatal errors so UI actions are not blocked |
| Discovery memory writes | Non-fatal; scraping continues if semantic/episodic memory is temporarily unavailable |
| In-memory demo stores | Workspace, recruiter JD, hierarchy, and discovery session state can reset on process restart |
| Schema drift risk | Enhanced profile, tracker, and behavioral query code should stay aligned with graph and Postgres initialization schemas |

### Validation Surface

| Command or file | What it validates |
| --- | --- |
| `pytest` / `tests/test_synthetic_validation.py` | DSN normalization, query builder, fallback behavior, memory write contract, parser behavior |
| `tests/test_discovery_pipeline.py` | Job discovery pipeline units |
| `tests/test_ai_gateway.py`, `tests/test_settings.py` | Provider adapters, task routing, JSON parsing, errors, costs, and embedding dimensions |
| `tests/test_ai_gateway_integration.py`, `tests/test_ai_service_integration.py` | Real local HTTP transport through generation, resume, discovery, jobs, and embedding paths |
| `tests/test_brain_ai_integration.py`, `test_support/container_smoke.py` | Brain match, research, audit, and synthesis under the Python 3.12 service runtime |
| `scripts/smoke_api.py` | End-to-end API availability across Brain, Career DNA, jobs, recruiter, candidate, graph-adjacent endpoints |
| `tests/test_profile_browser.py`, `tests/test_full_stack_browser.py` | Mock-isolated UI coverage plus a real UI/API resume upload and Career DNA match |
| `git diff --check` | Whitespace and patch hygiene |

### Extension Points

| Change | Preferred location |
| --- | --- |
| Add a Brain task | Add request type in `REQUEST_REGISTRY`, implement agent in `brain_api/agents/`, register it in `AGENT_REGISTRY` |
| Add a Career DNA graph query | Add query module under `career_dna_service/graph/queries/`, expose endpoint in `career_dna_service/main.py` |
| Add a job source | Extend `job_scraper/scraper.py`, normalize in `parser.py`, keep persistence in `storage.py` |
| Add memory facts | Add fact type/key usage in `memory/semantic.py` and callers; preserve confidence semantics |
| Add UI workflow | Extend `ui/index.html` with explicit API boundary and local fallback for provider-unavailable states |
| Add a non-compatible AI provider | Implement the gateway provider contract and register it with `register_provider`; application code stays unchanged |
