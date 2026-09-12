# Quickstart - Run the Brain locally

## Prerequisites

- Docker + Docker Compose
- Credentials for the selected generation provider. Anthropic, OpenAI, and OpenAI-compatible endpoints are supported out of the box; compatible local endpoints may not require a key.
- Credentials for the selected embedding provider are optional. The stack runs without embeddings; vector-similarity enrichment is skipped.

## 1. Configure

```bash
cd career-intelligence-platform
cp .env.example .env
```

Edit `.env`:

```env
AI_PROVIDER=anthropic
AI_API_KEY=sk-ant-...              # or use legacy ANTHROPIC_API_KEY
AI_MODEL_DEFAULT=claude-sonnet-4-6
AI_MODEL_REASONING=claude-sonnet-4-6

EMBEDDING_PROVIDER=openai
EMBEDDING_API_KEY=sk-...           # optional; or use legacy OPENAI_API_KEY
EMBEDDING_MODEL=text-embedding-3-large
EMBEDDING_DIMENSIONS=1536
EMBEDDING_INPUT_COST_PER_MILLION=0.13
NEO4J_VECTOR_DIMENSIONS=1536
NEO4J_PASSWORD=choose-a-password
POSTGRES_USER=brain
POSTGRES_PASSWORD=choose-a-password
POSTGRES_DB=brain
BRAIN_ENV=development
```

The default development stack preserves local demo sign-in. To test Google SSO,
create a Google OAuth 2.0 Web client with `http://localhost:3000` as an
Authorized JavaScript origin, then add:

```env
GOOGLE_CLIENT_ID=<your-web-client-id>.apps.googleusercontent.com
AUTH_SESSION_SECRET=<at-least-32-random-bytes>
AUTH_REQUIRED=true
AUTH_COOKIE_SECURE=false
```

Brain verifies the Google credential, stores the provider-subject to
`person_id` mapping in PostgreSQL, and issues an HttpOnly signed session shared
with Career DNA. Recruiter/admin access still requires the configured bearer
OIDC roles; browser sessions are candidate-only. Keep
`BRAIN_INTERNAL_SHARED_SECRET` separate for service-to-service requests.

Email/password sign-up and sign-in work with only `AUTH_SESSION_SECRET` set
(no Google client needed) and are on by default; set
`AUTH_PASSWORD_ENABLED=false` to hide them. The sign-in page at
`/product/signup.html` offers both. Passwords are hashed with Argon2id and
never leave the server; there is no password reset until outbound email
exists.

## 2. Start the stack

```bash
docker compose up --build
```

Services start in dependency order:
1. **Redis 7** (`redis:6379` inside Docker; not exposed to the host)
2. **PostgreSQL + TimescaleDB** (`localhost:5435` to container `5432`) - runs `infra/postgres/init.sql` on first boot
3. **Neo4j 5.18** (`localhost:7474` / `localhost:7687`) - runs `infra/neo4j/init.cypher` on first boot
4. **Career DNA Service** (`:8001`) — waits for Neo4j + Postgres + Redis healthy
5. **Brain API** (`:8000`) — waits for Career DNA Service healthy

First boot takes ~60s (Neo4j initialisation). Wait for:
```
brain_api  | INFO:     Application startup complete.
```

**Note:** Healthchecks use Python `urllib.request` — no `curl` required. The `python:3.12-slim` base image does not include `curl`.

## 3. Verify

```bash
curl http://localhost:8000/health
curl http://localhost:8001/health
```

Both responses include the active provider, whether it is configured, and the
non-secret model IDs. They never return API keys or base URLs.
`status: ok` confirms process liveness; AI workflows require
`llm_provider_configured: true`. Embeddings remain optional unless vector writes
are required for the workflow.

## 4. Run the full demo

```bash
python3 scripts/demo.py
```

This ingests a sample resume, fetches the Career DNA graph, then fires three brain invocations: `career_map`, `skill_gap`, and `offer_evaluation`. Prints formatted output including confidence scores, agent list, audit verdict, and synthesised answer.

Estimated cost: ~$0.10 USD.

## 5. Ingest a resume manually

The unauthenticated curl below is for the default local demo
(`AUTH_REQUIRED=false`). With Google authentication enabled, upload through the
UI so the browser sends the signed session cookie and CSRF token.

```bash
curl -X POST http://localhost:8001/career-dna/ingest/resume \
  -H "Content-Type: application/json" \
  -d '{
    "person_id": "person-001",
    "resume_text": "Jane Doe\nSenior PM at Stripe (2021–present)\nSkills: Python, SQL, Product Strategy"
  }'
```

Response:
```json
{
  "status": "ok",
  "person_id": "person-001",
  "nodes_created": 4,
  "edges_created": 4,
  "work_history_entries": 1,
  "skills_extracted": 3,
  "review_queue_size": 0
}
```

Skills with `canonical_confidence < 0.8` go to the review queue, while source
data that does not fit the canonical graph is retained in additional or
miscellaneous fields. After ingest, embedding generation for new Role nodes is
triggered automatically when the selected embedding provider is configured.

## Run the validation suite

```bash
# Unit and default regression suite
python3 -m pytest -q

# Release gate: Python 3.12 includes every Brain and Career Coaching module
uv run --isolated --python 3.12 \
  --with-requirements brain_api/requirements.txt \
  --with-requirements career_dna_service/requirements.txt \
  --with pytest==8.3.3 --with pytest-asyncio==0.24.0 \
  python -m pytest -q

# Transactional semantic-memory replacement against Postgres on host port 5435
POSTGRES_HOST=127.0.0.1 POSTGRES_HOST_PORT=${POSTGRES_HOST_PORT:-5435} \
RUN_POSTGRES_INTEGRATION=1 \
python3 -m pytest -q tests/test_semantic_memory.py tests/test_job_api_privacy.py

# Current-resume snapshots, graph transactions, and discovery rollback in Neo4j
RUN_NEO4J_INTEGRATION=1 RUN_NEO4J_INTEGRATION_TESTS=1 \
python3 -m pytest -q \
  tests/test_profile_integration.py \
  tests/test_resume_ingestion_lossless.py \
  tests/test_discovery_pipeline.py

# Real local HTTP provider, Career DNA, and Brain integration tests
RUN_AI_GATEWAY_INTEGRATION=1 RUN_AI_SERVICE_INTEGRATION=1 \
uv run --isolated --python 3.12 \
  --with-requirements brain_api/requirements.txt \
  --with-requirements career_dna_service/requirements.txt \
  --with pytest==8.3.3 --with pytest-asyncio==0.24.0 \
  python -m pytest -q \
  tests/test_ai_gateway_integration.py \
  tests/test_ai_service_integration.py \
  tests/test_brain_ai_integration.py

# Browser suite (requires Playwright Chromium)
RUN_BROWSER_TESTS=1 python3 -m pytest -q tests/test_profile_browser.py

# Google and email/password auth: unit, integration, and browser flows
python3 -m pytest -q \
  tests/test_auth_session.py \
  tests/test_google_auth.py \
  tests/test_password_auth.py \
  tests/test_google_session_authorization.py \
  tests/test_auth_configuration.py \
  tests/test_internal_api.py
RUN_BROWSER_TESTS=1 python3 -m pytest -q tests/test_google_auth_browser.py

# Real UI + prepared Docker APIs + local test provider, with no fetch mocking.
# See the complete provider/Compose preparation commands in the root README.
RUN_FULL_STACK_BROWSER_TESTS=1 EXPECTED_TEST_PROVIDER=openai_compatible \
python3 -m pytest -q tests/test_full_stack_browser.py

# Repeat after recreating the APIs with AI_PROVIDER=anthropic
RUN_FULL_STACK_BROWSER_TESTS=1 EXPECTED_TEST_PROVIDER=anthropic \
python3 -m pytest -q tests/test_full_stack_browser.py
```

The full-stack browser test starts a fresh workflow at each desktop and mobile
viewport, uploads aligned and unrelated files from `test-resumes/`, executes AI
job discovery through the configured provider, verifies the persisted match,
opens each live Career DNA match, and exercises multi-turn mentor, interview
question/answer feedback, salary, alternate-path, and career-roadmap coaching.
It writes validated screenshots to
`testruns/provider-portability/`. It uses person-scoped discovered jobs and does
not inject a job or mock browser network requests.

Paid-provider discovery tests require an explicit opt-in and a configured
provider plus live Neo4j:

```bash
RUN_PAID_AI_TESTS=1 python3 -m pytest -q tests/test_discovery_pipeline.py
```

To calibrate a real model across resume ingestion, Career DNA correlation,
repeated audited matching, multi-turn coaching, cost accounting, and deletion:

```bash
RUN_PAID_AI_E2E_QUALITY_TESTS=1 PAID_AI_QUALITY_RUNS=3 \
python3 -m pytest -q tests/test_paid_end_to_end_quality.py
```

This explicit opt-in uses the live provider configured in `.env` and incurs
provider charges.

## 6. Call the Brain

```bash
curl -X POST http://localhost:8000/brain/invoke \
  -H "Content-Type: application/json" \
  -d '{
    "user_id": "person-001",
    "surface": "web_app",
    "brain": "candidate",
    "request_type": "career_map",
    "payload": { "target_role": "VP of Product" }
  }'
```

Valid `request_type` values: `career_map`, `skill_gap`, `job_match`, `offer_evaluation`, `mentor_session`, `resume_tailor`, `behavioral_profile`, `retention_predict`

## 7. Grant behavioral consent (required before behavioral_profile requests)

```bash
curl -X POST http://localhost:8001/career-dna/consent \
  -H "Content-Type: application/json" \
  -d '{
    "person_id": "person-001",
    "purpose": "behavioral_profile",
    "scope": ["work_style", "risk_tolerance", "motivators"],
    "expires_days": 365
  }'
```

Without this, any `behavioral_profile` or `retention_predict` request returns 403.

## 8. Inspect the graph

Neo4j Browser: `http://localhost:7474`
Login: `neo4j` / your `NEO4J_PASSWORD`

```cypher
// See all Career DNA nodes
MATCH (p:Person)-[:HELD_ROLE]->(r:Role)-[:AT_EMPLOYER]->(e:Employer)
RETURN p, r, e LIMIT 25

// Check skill edges
MATCH (p:Person {id: "person-001"})-[hs:HAS_SKILL]->(s:Skill)
RETURN s.canonical_id, hs.proficiency, hs.is_primary

// Check episodic memory (Brain invocation history)
SELECT session_id, turn_type, content, occurred_at
FROM episodic_memory
WHERE person_id = 'person-001'
ORDER BY occurred_at DESC
LIMIT 20;
```

---

## Plug into your website

```python
import httpx

async def ask_brain(user_id: str, request_type: str, payload: dict):
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "http://brain-api:8000/brain/invoke",
            json={
                "user_id": user_id,
                "surface": "web_app",
                "brain": "candidate",
                "request_type": request_type,
                "payload": payload,
            },
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()
```

Your website never imports Neo4j, never writes Cypher, never knows about agents or models. One endpoint, one call.

---

## Stopping

```bash
docker compose down        # stop services, keep data volumes
docker compose down -v     # stop services AND wipe all data (clean slate)
```
