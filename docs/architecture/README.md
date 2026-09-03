# Job Genie Architecture README

## Flow Diagram

```mermaid
flowchart LR
    user["Job seeker / recruiter / coach"] --> ui["Browser SPA<br/>ui/index.html"]

    ui -->|Google ID credential| auth["Google auth routes<br/>server verification and signed session"]
    auth --> google["Google Identity Services"]
    auth --> pg
    ui -->|signed cookie, CSRF, AI tasks| brain["Brain API<br/>FastAPI :8000"]
    ui -->|signed cookie, CSRF, resume/jobs/profile| dna["Career DNA Service<br/>FastAPI :8001"]

    brain --> decision["Decision Engine<br/>request type to agent plan"]
    decision --> coordinator["Agent Coordinator<br/>context, budget, strategy"]
    coordinator --> agents["Brain Agents<br/>mentor, planner, job_match_11d,<br/>job_query_generator, interview_prep,<br/>salary_intelligence, recruiter_brain"]
    agents --> auditor["Auditor<br/>risk and confidence checks"]
    auditor --> synthesis["Synthesis Engine<br/>final result and explanation"]

    dna --> ingest["Resume and file ingestion<br/>PDF, DOCX, TXT"]
    dna --> graphq["Career graph queries<br/>profile, skill gap, trajectory,<br/>tracker, referrals"]
    dna --> jobs["Job discovery<br/>AI queries, SerpAPI, scoring, storage"]
    dna --> proof["Proof, outcomes, company, shortlist APIs"]

    ingest --> gateway["AI Gateway<br/>task model routing, normalized responses,<br/>usage and cost metadata"]
    agents --> gateway
    jobs --> gateway
    gateway --> providers["Generation providers<br/>Anthropic, OpenAI-compatible,<br/>or registered adapter"]
    jobs --> serpapi["SerpAPI / Google Jobs"]
    dna --> embeddings["Embedding Gateway<br/>OpenAI-compatible or registered adapter"]

    brain --> pg["Postgres / TimescaleDB<br/>semantic, episodic, behavioral,<br/>jobs, audit, configs"]
    dna --> pg
    dna --> neo4j["Neo4j<br/>Career DNA graph"]
    brain --> redis["Redis<br/>cache/session support"]
    dna --> redis
```

## Sequence Diagram

```mermaid
sequenceDiagram
    autonumber
    actor Seeker as Job seeker
    participant UI as Browser SPA
    participant Google as Google Identity Services
    participant DNA as Career DNA Service :8001
    participant Brain as Brain API :8000
    participant Gateway as AI Gateway
    participant Provider as Configured AI provider
    participant Search as SerpAPI
    participant PG as Postgres
    participant Graph as Neo4j

    Seeker->>UI: Select Continue with Google
    UI->>Google: Request Google ID credential
    Google-->>UI: Signed ID token
    UI->>Brain: POST /auth/google with credential and login CSRF
    Brain->>Google: Verify signature, issuer, audience, expiry
    Brain->>PG: Upsert Google sub to stable person_id
    Brain-->>UI: HttpOnly signed session and CSRF token
    Seeker->>UI: Choose target role and upload resume
    UI->>DNA: POST /career-dna/ingest/resume/upload
    DNA->>Gateway: Generate extraction JSON (extraction task)
    Gateway->>Provider: Provider-native request using configured model
    Provider-->>Gateway: Text and token usage
    Gateway-->>DNA: Normalized JSON and cost metadata
    DNA->>Graph: Write Person, Role, Employer, Skill, Achievement nodes
    DNA->>PG: Write semantic and episodic memory events
    DNA-->>UI: Ingest status and profile summary

    UI->>DNA: POST /jobs/scrape-for-person
    DNA->>PG: Persist onboarding facts in semantic_memory
    DNA->>Brain: POST /brain/invoke request_type=job_discover
    Brain->>Gateway: Generate targeted search queries (discovery task)
    Gateway->>Provider: Provider-native request
    Provider-->>Gateway: Search query JSON
    Brain-->>DNA: AI-generated query list
    DNA->>Search: Fetch Google Jobs results
    DNA->>PG: Store discovered_jobs with local pre-rank
    UI->>DNA: GET /jobs/discovered
    DNA-->>UI: Ranked job cards

    Seeker->>UI: Open job match details
    UI->>Brain: POST /brain/invoke request_type=job_match
    Brain->>DNA: GET /career-dna/{person_id}
    Brain->>Gateway: Run job_match_11d (matching task)
    Gateway->>Provider: Provider-native request
    Provider-->>Gateway: Match JSON and token usage
    Brain->>PG: Append invoke_start and invoke_complete events
    Brain-->>UI: AI match score, rationale, warnings
```

## Architecture

Job Genie is a career intelligence platform built around two Python/FastAPI backend services and a vanilla browser SPA. The system is intentionally AI-first: resume understanding, job query generation, recruiter analysis, candidate matching, resume optimization, interview prep, and career planning route through Brain agents when an LLM provider is configured. Local deterministic logic exists for resilience, validation, pre-ranking, and graceful fallback; it is not the main intelligence layer.

### Runtime Topology

| Runtime | Default host port | Internal port | Responsibility |
| --- | ---: | ---: | --- |
| `brain_api` | `8000` | `8000` | Unified AI orchestration API, candidate Brain, recruiter Brain, workspaces |
| `career_dna_service` | `8001` | `8001` | Resume ingestion, Career DNA graph, job discovery, outcomes, referrals |
| `brain_ui` | `3000` in Docker, often `3456` for local dev | `80` | Static SPA served from `ui/` |
| `postgres` | `5435` by default via `POSTGRES_HOST_PORT` | `5432` | Semantic, episodic, behavioral memory, jobs, audit data |
| `neo4j` | `7474` HTTP, `7687` Bolt | same | Career trajectory and candidate/company graph |
| `redis` | internal only | `6379` | Cache and operational support |

### External Dependencies

| Dependency | Used by | Purpose |
| --- | --- | --- |
| Configured generation provider | Brain API, Career DNA ingestion, job discovery | Resume extraction, agent reasoning, recruiter intelligence, query generation, synthesis |
| Configured embedding provider | Career DNA service | Optional graph/vector embeddings for people, roles, and skills |
| SerpAPI | Job discovery | Google Jobs retrieval |
| GitHub API | Proof-of-work ingestion | Repository/project proof import |

### Service Responsibilities

| Component | Key files | Responsibilities |
| --- | --- | --- |
| Browser SPA | `ui/index.html`, `ui/api-client.js`, `ui/serve.py` | Role-based UI, centralized authenticated API client, onboarding, resume upload, job cards, recruiter workflows, Brain chat, interview prep |
| Brain API | `brain_api/main.py` | Single Brain entry point, recruiter endpoints, candidate intelligence endpoints, workspace orchestration |
| Brain orchestration | `brain_api/orchestrator/*` | Request classification, agent selection, confidence thresholds, shallow/deep execution strategy |
| Brain agents | `brain_api/agents/*` | AI task implementations for job discovery, 11D matching, mentoring, planning, salary, interview prep, recruiter intelligence |
| Career DNA API | `career_dna_service/main.py` | Profile retrieval, resume ingestion, graph queries, discovery chat, outcomes, proof, company, referral, shortlist endpoints |
| Job discovery | `career_dna_service/job_scraper/*` | AI query generation, SerpAPI retrieval, parsing, local pre-rank, Postgres persistence |
| Memory | `memory/*` | Semantic facts, episodic event log, consent-gated behavioral attributes |
| Infrastructure | `docker-compose.yml`, `infra/postgres/init.sql` | Local service wiring, database initialization, health checks |

### Data Architecture

Postgres owns durable relational state used by both services:

| Table | Owner | Purpose |
| --- | --- | --- |
| `semantic_memory` | Memory layer | Mutable structured facts such as target role, skills, preferences, salary expectations |
| `episodic_memory` | Memory layer and Brain API | Append-only event history for Brain calls, onboarding, job interactions, resume events |
| `behavioral_memory` | Memory layer | Consent-gated inferred attributes such as risk tolerance and work style |
| `consent_records` | Memory layer | Consent state for behavioral and high-sensitivity features |
| `event_log` | Career DNA service | Immutable audit trail for graph operations |
| `discovered_jobs` | Job discovery | Scraped or generated jobs with local and AI match metadata |
| `job_search_configs` | Job discovery | Seed and user-configured job search query schedules |
| `auth_accounts` | Brain authentication | Stable Google `sub` to internal `person_id` mapping and current account metadata |

Neo4j owns relationship-heavy Career DNA data: people, roles, employers, skills, achievements, degrees, applications, referrals, company metadata, and career transitions. Resume ingestion maintains one current resume-owned subgraph per person: stable person-owned identities are upserted, stale facts are pruned atomically, and shared employer/skill/institution/certification taxonomy nodes are retained. Each UI selection first receives a server-issued person-scoped order. Snapshot lookup and reuse occur under the cross-process per-person ingestion guard, and the commit path rechecks both that order and the fingerprint after AI extraction. A lower order, or an equal order carrying different content, cannot replace the current graph; an exact repeat advances the accepted order without another extraction. Post-commit person and role embedding writes re-acquire that same guard and recheck the accepted fingerprint and order before storing vectors, so an older in-flight model response cannot cross a replacement transaction. UI uploads remain bound to the account that selected them, while profile refreshes are cancellable and do not block the upload queue. Successful commits invalidate in-flight Insights reads, and a browser storage event refreshes the winning profile in other open tabs for the same person. On the first post-upgrade upload, structurally identifiable markerless v1 resume records are migrated into the same stale-record cleanup. The file fingerprint is provenance and replay metadata rather than a graph-version key. The graph is read by skill gap, trajectory, tracker, referral, and narrative endpoints.

Redis is used as a cache/support store. The system must remain functionally correct when cache reads miss.

### AI Architecture

The AI path is layered:

1. The UI or Career DNA service calls `POST /brain/invoke` with a concrete `request_type`.
2. `DecisionEngine` maps the request to one or more agents. Unknown request types can be classified by a triage model, then fall back to `planner`.
3. `AgentCoordinator` fetches Career DNA context, merges caller-supplied context, applies budget tiers, and runs either a shallow single-agent strategy or a deep planner/worker/critic strategy.
4. Agents call the shared `ai_gateway` through `BaseAgent._llm`; task classes select independently configured model IDs.
5. `Auditor` checks every Brain output before user delivery.
6. `SynthesisEngine` produces the final result, explanation, confidence, warnings, and trace ID.

Important AI-first paths:

| Workflow | AI component | Deterministic support |
| --- | --- | --- |
| Resume ingestion | The configured extraction model produces structured resume JSON | Confidence gates, canonicalization, lossless miscellaneous fields, graph writes |
| Job discovery | `job_query_generator` creates search queries | Local query builder fallback and local job pre-rank |
| Candidate and recruiter job match | `job_match_11d` evaluates fit | Response shaping and unavailable-state handling |
| Recruiter workflows | `recruiter_brain` analyzes JDs, candidates, questions, offer strategy | Graph candidate retrieval and shortlist persistence |
| AI Career Coach | `mentor` through audited `/brain/invoke` | Stable person-scoped session ID and bounded persisted conversation context |
| Career roadmap | Audited `career_forecasting`, `salary_intelligence`, and `alternate_path` calls | Contract validation and explicit unavailable states |
| Interview prep | Audited `interview_prep_agent` question generation and answer evaluation | Schema normalization plus local questions only when AI is unavailable |

### Request Boundaries

Nginx exposes both APIs under the UI origin (`/api/brain` and `/api/dna`).
Brain verifies Google credentials and issues a signed HttpOnly session shared by
both services. Every candidate-owned route compares the request `person_id` with
the authenticated session identity. Unsafe browser methods also require a CSRF
token. Brain-to-Career-DNA calls carry a derived backend-only credential so
internal orchestration remains authorized without exposing that credential to
the browser. The public Nginx proxy removes any client-supplied internal service
credential before forwarding browser requests.

All browser traffic goes through `ui/api-client.js`, which centrally owns API
base URLs, credentials, and CSRF headers. All Brain-to-Career-DNA HTTP traffic
goes through `brain_api/internal_api.py`, which centrally owns endpoint paths,
service authentication, URL encoding, and timeouts.

| UI need | API boundary |
| --- | --- |
| General AI reasoning, job match, recruiter AI, resume optimization | `Brain API :8000` |
| Resume upload, profile graph, jobs, interactions, outcomes, referrals | `Career DNA Service :8001` |
| Job discovery AI query generation | Career DNA calls `Brain API :8000` internally |
| Candidate narratives for recruiter evaluation | Brain calls `Career DNA Service :8001` internally |

Authentication-specific boundaries:

| Boundary | Enforcement |
| --- | --- |
| Google credential to Brain | Official `google-auth` verification of signature, issuer, audience, expiry, verified email, and optional hosted domain |
| Google identity to Career DNA | Immutable Google `sub` maps to a stable UUID `person_id`; email is metadata, not identity |
| Browser session | HMAC-SHA256 signed, expiring, HttpOnly, SameSite=Lax cookie |
| Browser mutation | Session-bound `X-CSRF-Token` |
| Person-owned API | Authenticated `person_id` equality check |
| Brain to Career DNA | Derived `X-Job-Genie-Service-Token`, never returned to the client |
| Browser proxy to APIs | Client-supplied internal service-token header is stripped |

Google authentication establishes account identity; the role selector remains a
UI preference. Organization membership and recruiter/coach RBAC require a
separate server-managed authorization model before privileged production use.

### Reliability And Fallbacks

The system favors explicit degraded states over fake confidence:

| Failure area | Behavior |
| --- | --- |
| Missing selected-provider configuration | Brain agents report unavailable; resume ingestion returns a clear provider-configuration error |
| Provider timeout, rate limit, or 5xx | The gateway returns a typed retryable error without leaking credentials |
| Audit model unavailable | The result is annotated as unaudited instead of receiving a false passing score |
| Brain query generation failure | Job discovery falls back to deterministic query construction |
| Graph unavailable | Career DNA graph endpoints return `503` with a user-actionable message |
| Memory write failure during job scrape | Logged as non-fatal so discovery can continue |
| Episodic write failure during Brain invoke | Best-effort background task, never blocks response |
| Cache miss or cache failure | Services recompute from Postgres or Neo4j |

### Related Documentation

- `docs/component-design/README.md` for detailed component and low-level design.
- `docs/architecture.md` for the original project architecture notes.
- `docs/api.md` for endpoint contracts.
- `docs/quickstart.md` for local setup.
- `docs/CORE.md` for design principles around confidence, privacy, and auditor gates.
- `docs/BUILDMAP.md` for feature inventory and known gaps.
- `docs/decisions/` for architecture decision records.
