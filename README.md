# Starity Career Intelligence Platform

Pluggable cognitive backend. Any surface calls `POST /brain/invoke` and gets back a result, confidence score, and explanation. The internals (Neo4j, agents, Cypher) are invisible to the caller.

## Run the Complete App with Docker

Yes. The repository includes the UI, Brain API, Career DNA service, Neo4j,
PostgreSQL, and Redis in one Docker Compose stack. After the one-time environment
setup, the complete application starts with one command.

Prerequisites:

- Docker Desktop with Docker Compose v2
- Credentials for the generation and embedding providers you enable

### 1. Configure the environment

```bash
cp .env.example .env
```

Replace the placeholder credentials in `.env`:

```dotenv
ANTHROPIC_API_KEY=<your-anthropic-key>
OPENAI_API_KEY=<your-openai-key>
```

The `.env` file is ignored by Git. The default configuration uses Anthropic for
generation and OpenAI `text-embedding-3-large` for embeddings. To use another
model or an OpenAI-compatible provider, follow the configuration in
[AI Provider Portability](#ai-provider-portability).

Local Docker keeps the existing demo sign-in available by default. To exercise
Google SSO locally, create a Google OAuth 2.0 Web client, add
`http://localhost:3000` as an Authorized JavaScript origin, and set:

```dotenv
GOOGLE_CLIENT_ID=<your-web-client-id>.apps.googleusercontent.com
AUTH_SESSION_SECRET=<at-least-32-random-bytes>
AUTH_REQUIRED=true
AUTH_COOKIE_SECURE=false
```

`AUTH_SESSION_SECRET`, `AUTH_COOKIE_NAME`, and the session policy are shared by
Brain and Career DNA so one server-verified, HttpOnly cookie works through both
UI proxy paths. The Google subject is mapped server-side to the canonical
`person_id`; the browser never derives identity from the Google token. Google
sessions have candidate permissions only. Existing bearer OIDC remains the
source of recruiter/admin roles, and `BRAIN_INTERNAL_SHARED_SECRET` remains a
separate server-to-server credential.

Email/password sign-up and sign-in (`POST /auth/signup`, `POST /auth/login`)
are on whenever the session secret is configured and `AUTH_PASSWORD_ENABLED`
is not `false`; they need no Google client. Passwords are hashed with Argon2id
at the OWASP-recommended cost and stored in `auth_accounts.password_hash`;
sign-in attempts are rate limited per address (in Redis when `REDIS_URL` is
set, keyed on the client address `AUTH_TRUSTED_PROXY_HOPS` selects). A typed
email is unverified, so a password account is always its own identity: it
never joins a Google account's profile by email, and a Google sign-in never
joins a password account. Setting `AUTH_ALLOWED_GOOGLE_DOMAINS` switches
password sign-in off, because a typed address cannot satisfy a Workspace
allowlist. There is no password-reset flow yet: it needs outbound email,
which this stack does not send.

For production, also set `BRAIN_ENV=production`,
`CAREER_DNA_ENV=production`, `AUTH_COOKIE_SECURE=true`, and
`AUTH_REQUIRED=true`. Use a new random session secret and the production HTTPS
origin in the Google client configuration. Do not reuse any AI, OIDC, or
internal-service secret as the session secret.

### 2. Build and start everything

```bash
docker compose up --build -d
```

The first build can take several minutes. Check that the services are running:

```bash
docker compose ps
curl -fsS http://localhost:8000/health
curl -fsS http://localhost:8001/health
```

Both API containers should report healthy before testing AI workflows. Their
health responses also show whether the configured generation and embedding
providers are ready, without exposing credentials.

### 3. Open the application

- UI: `http://localhost:3000`
- Brain API and Swagger: `http://localhost:8000/docs`
- Career DNA API and Swagger: `http://localhost:8001/docs`
- Voice service health: `http://localhost:8002/health`
- Neo4j Browser: `http://localhost:7474`
- PostgreSQL from the host: `localhost:5435`

Redis is available only inside the Docker network.
Brain applies the versioned SQL files in `infra/postgres/migrations/` during
startup, recording each filename and checksum in `schema_migrations`. This gives
both new and existing PostgreSQL volumes the coaching and billing schema upgrades,
while refusing to run if an already-applied migration has changed. Historical
duplicate Razorpay claims are preserved in
`subscription_payment_conflicts`; every account involved is placed in
`payment_review` before unique payment constraints are applied. Verified payments
are also written to the immutable `payment_activations` ledger, so an older
payment cannot be replayed after a later renewal. The ledger keeps only a hashed
subject identifier, so account erasure removes personal data without deleting the
provider-order evidence needed to prevent replay.

The coach UI uses ElevenLabs browser sessions by default. Set
`ELEVENLABS_API_KEY` and `ELEVENLABS_AGENT_ID` to enable voice. Google Cloud
STT/TTS remains selectable for server-managed integrations, but the bundled
browser transport does not use it directly. Browser session handoff goes through
the authenticated Brain API; `VOICE_SESSION_SHARED_SECRET` is used only between
Brain and the voice service. Ending a call atomically revokes the browser token and
stores a Redis-backed usage-finalization record. The voice service retries delivery
to Brain until its session-idempotent accounting endpoint accepts it.

In production, voice additionally depends on two things outside this
repository's code: the CloudFront CSP must allow `blob:` in `script-src`
(the ElevenLabs client loads its AudioWorklets from blob URLs — see
`docs/architecture.md`, Voice Pipeline), and the ElevenLabs agent must have
the `custom_llm_extra_body` override enabled and its Custom LLM pointed at the
bridge (exact settings in `docs/api.md`, Voice Agent Service).

Account deletion establishes the durable Career DNA write barrier before object
cleanup. It sweeps all per-person R2 prefixes immediately and stores a delayed,
retryable sweep in `privacy_object_deletion_jobs` for after outstanding presigned
upload URLs have expired. It also removes person-scoped usage, voice-session, and
voice-finalization records from Redis. Individual document deletion uses the same
delayed sweep for its exact object key. Both the canonical UI and additive
Settings page call Brain's coordinated deletion endpoint.

For staging or production, set `BRAIN_ENV` and `CAREER_DNA_ENV` to the deployment
environment. Leave `CAREER_DNA_AUTH_POLICY` blank, or set it to `hybrid`, to
accept Google candidate sessions plus verified bearer OIDC. Use `session` for a
Google candidate-only deployment or `oidc` to require bearer OIDC exclusively.
Configure `AUTH_ISSUER`, `AUTH_JWKS_URL`, `AUTH_AUDIENCE`, and
`AUTH_JWT_ALGORITHMS` when bearer OIDC is enabled. Person-scoped endpoints derive
ownership from the verified session or bearer and fail closed if authentication
is missing or incomplete. After an identity has been deleted, bearer access for
its next account lifetime also requires provider-signed numeric `iat` and
`auth_time` claims that are both newer than the reactivation cutoff; configure
the provider to force a fresh login and emit `auth_time` for that flow. Configure
`CAREER_DNA_PRIVILEGED_ROLES` and `BRAIN_PRIVILEGED_ROLES` with the trusted
recruiter/admin token roles. Also set distinct random values for
`BRAIN_INTERNAL_SHARED_SECRET`, `VOICE_SESSION_SHARED_SECRET`, and
`BRIDGE_SHARED_SECRET`; these protect server-to-server voice calls, session
handoff, and the provider callback bridge.

Docker uses `/health` for core process health, preserving the
`career-dna-release` startup contract. `/ready` is a separate deployment diagnostic
that probes PostgreSQL, Redis, Neo4j, required upstream services, and production
AI/auth/storage configuration.

The canonical release entry point remains `ui/index.html`, including its tested
resume upload, graph update, duplicate prevention, report, and deletion workflows.
The standalone coach, roadmap, pricing, settings, signup, and voice pages imported
from `Starity-Merged` remain available as additive paths. They do not replace the
canonical entry point. Their calls flow through `ui/starity-api.js`, which
centralizes service URLs, Google-session CSRF restoration, and bearer-token
forwarding. Standalone pages can use the shared Google candidate session;
role-bearing recruiter/admin access still uses verified OIDC. The standalone
`profile.html`, `resume.html`, and `analytics.html` fixture pages require an
explicit `?demo=1`; ordinary navigation redirects to the canonical `index.html`
report so sample presentation data cannot be mistaken for a real user outcome.

The additive signup flow preserves every questionnaire answer as structured JSON
and sends it with the graph-backed narrative to AI discovery. Career DNA stores
the exact answers in a stable `AdditionalEvidence` node under the
`onboarding_answers` category, including fields that do not fit the typed graph
model. Repeating onboarding updates that evidence rather than duplicating it.

### Common commands

```bash
# Follow application logs
docker compose logs -f brain_api career_dna_service brain_ui

# Stop the app while preserving database volumes
docker compose down

# Start it again without rebuilding
docker compose up -d

# Rebuild after code or dependency changes
docker compose up --build -d
```

If an AI feature is unavailable while the containers remain healthy, inspect the
API health responses and confirm that the relevant provider key and model IDs in
`.env` are valid.

## AI Provider Portability

All generation calls go through the shared `ai_gateway` contract. The included
wire adapters support Anthropic Messages, OpenAI Chat Completions, and OpenRouter's
OpenAI-compatible API. `LLM_API_KEY` is the canonical shared credential. The
legacy `AI_API_KEY`, `EMBEDDING_API_KEY`, `ANTHROPIC_API_KEY`, and
`OPENAI_API_KEY` variables remain fallbacks for direct-provider operation and
rollback. Production injects `LLM_API_KEY` from Secrets Manager; it is never a
Terraform variable or container `environment` value.

Production OpenRouter configuration is equivalent to:

```dotenv
LLM_API_KEY=<openrouter-key>
AI_PROVIDER=openrouter
AI_BASE_URL=https://openrouter.ai/api/v1
AI_MODEL_TRIAGE=anthropic/claude-haiku-4.5
AI_MODEL_EXTRACTION=anthropic/claude-sonnet-5
# Optional: a stronger model for the resume sections that need reasoning
# (experience, achievements, skills). Unset, one call reads the whole resume.
# AI_MODEL_EXTRACTION_REASONING=anthropic/claude-opus-4.8
AI_MODEL_REASONING=anthropic/claude-sonnet-4.6
AI_MODEL_FRONTIER=anthropic/claude-opus-4.8
EMBEDDING_PROVIDER=openrouter
EMBEDDING_BASE_URL=https://openrouter.ai/api/v1
EMBEDDING_MODEL=openai/text-embedding-3-large
EMBEDDING_DIMENSIONS=1536
OPENROUTER_HTTP_REFERER=https://coach.starity.co
OPENROUTER_APP_TITLE=Starity Career Intelligence
OPENROUTER_DATA_COLLECTION=deny
OPENROUTER_ZDR=true
OPENROUTER_ALLOW_FALLBACKS=true
OPENROUTER_REQUIRE_PARAMETERS=false
```

The OpenRouter adapter also accepts `OPEN_ROUTER_API_KEY` and
`OPENROUTER_API_KEY` for local compatibility, but production standardizes on
`LLM_API_KEY`. `OPENROUTER_DATA_COLLECTION=deny` and `OPENROUTER_ZDR=true`
restrict requests to eligible privacy-preserving endpoints. Provider fallbacks
still obey those filters. Set `OPENROUTER_PROVIDER_ORDER` to a comma-separated
provider-slug list only when a deterministic upstream preference is required.
`OPENROUTER_REQUIRE_PARAMETERS` stays false because some eligible models do not
advertise every optional Chat Completions parameter even though they process the
request correctly; set it true only after validating every configured model.
The adapter also derives OpenRouter's per-request `provider.max_price` ceiling
from `AI_MODEL_PRICING_JSON` (or the fallback generation rates) and from
`EMBEDDING_INPUT_COST_PER_MILLION`. This keeps provider fallbacks within the
same rates used for pre-call budget reservation; raise the configured rate when
you intentionally allow a more expensive endpoint.

To switch to direct OpenAI, set `AI_PROVIDER=openai`, update `LLM_API_KEY`, clear
`AI_BASE_URL` so the built-in OpenAI endpoint is used, and change the `AI_MODEL_*`
values to OpenAI model IDs. If embeddings also move to direct OpenAI, set
`EMBEDDING_PROVIDER=openai` and clear `EMBEDDING_BASE_URL`; the matching channels
can share `LLM_API_KEY`. To switch to direct Anthropic, set
`AI_PROVIDER=anthropic`, update the key, clear `AI_BASE_URL`, and use Anthropic
model IDs. Embeddings have their own provider/base/model values because changing
their vector dimensions also requires rebuilding the Neo4j vector indexes. To use
an OpenAI-compatible server such as Ollama or vLLM, set
`AI_PROVIDER=openai_compatible`, `AI_BASE_URL` (including `/v1`), and the task
models exposed in `.env.example`. Local compatible servers may leave
`LLM_API_KEY` blank. `AI_MAX_TOKENS_FIELD` and `AI_INSTRUCTION_ROLE` provide
escape hatches for endpoints whose chat-completion dialect differs. Each accepts
either one value for the whole deployment or a JSON object with `default` and
per-model overrides, so legacy chat models and newer reasoning models can share
one deployment.
Providers with a different wire schema (for example, a Responses-only endpoint)
need a small registered adapter; model IDs and environment values alone cannot
change the response protocol.

Set `AI_INPUT_COST_PER_MILLION` and `AI_OUTPUT_COST_PER_MILLION` for a global
cost estimate, or supply exact model rates through `AI_MODEL_PRICING_JSON`.
Direct Anthropic and provider-qualified OpenRouter Claude model IDs include
model-specific defaults; explicit JSON rates override them, while unknown models
use the configurable global rates.
Agent cost reporting then uses the selected model's effective rates.

Generation models are independently configurable for triage, reasoning,
frontier, extraction, matching, synthesis, audit, recruiter, discovery,
behavioral inference, and job generation. Extraction is deliberately not tied
to the triage model: it emits roughly two output tokens per input character,
so it needs a model with a large output ceiling (Sonnet 5 returns 128K;
Haiku 4.5 returns 64K, which limits a résumé to roughly five dense pages),
while triage and audit are short calls that gain nothing from it. In
Terraform this is `ai_model_extraction`; leave it empty to fall back to
`ai_model_triage`. Every slug in use needs an `ai_model_pricing` entry, or
spend accounting reports `cost_complete=False`. `GET /health` on each API reports the
active provider and model IDs without returning credentials.

The Docker health check is a process-liveness check so graph and non-AI APIs can
still run in a degraded environment. Before accepting AI traffic, deployment
readiness checks must also require `llm_provider_configured: true` (and
`embedding_provider_configured: true` where vector writes are required).

**That flag only means a credential is configured, not that the account is
funded.** An exhausted OpenRouter balance fails every model call with
`402 Payment Required` while `/ready` and `/health` stay green. Treat a green
readiness check as necessary, not sufficient, and exercise a real model path
before declaring a deployment healthy — or watch the service logs for
`provider_error … status=402`. Note also that OpenRouter checks the *reserved*
`max_tokens` against the balance, not the eventual usage, so a large
extraction budget fails on a thin balance even when the actual spend would
have been small.

Embeddings use a separate OpenAI-compatible contract configured with
`EMBEDDING_PROVIDER`, `EMBEDDING_BASE_URL`, `EMBEDDING_MODEL`, and
`EMBEDDING_DIMENSIONS`. Embedding accounting uses the independent input-only
`EMBEDDING_INPUT_COST_PER_MILLION` rate instead of generation-model pricing.
Keep `EMBEDDING_DIMENSIONS=1536` with the currently provisioned Neo4j vector
indexes, or recreate those indexes at the new dimension. After recreating them,
set `NEO4J_VECTOR_DIMENSIONS` to the same value; the gateway rejects mismatched
vectors before they are written.

## Testing

Install the app and test dependencies first:

```bash
python3 -m pip install -r career_dna_service/requirements.txt -r brain_api/requirements.txt
python3 -m pip install pytest pytest-asyncio
```

Run the default test suite:

```bash
python3 -m pytest -q
```

Run the focused Google session, authorization, configuration, and API-boundary
tests:

```bash
python3 -m pytest -q \
  tests/test_auth_session.py \
  tests/test_google_auth.py \
  tests/test_google_session_authorization.py \
  tests/test_auth_configuration.py \
  tests/test_internal_api.py
```

Run the Google sign-in UI flow at desktop and mobile sizes. This test stubs only
the external Google credential callback and API responses; it verifies the
server-issued person ID, cookie forwarding, CSRF header, and logout behavior:

```bash
RUN_BROWSER_TESTS=1 python3 -m pytest -q tests/test_google_auth_browser.py
```

The release gate must run on Python 3.12 so Brain, Career Coaching, and provider
contract tests are not skipped by an older host interpreter:

```bash
uv run --isolated --python 3.12 \
  --with-requirements brain_api/requirements.txt \
  --with-requirements career_dna_service/requirements.txt \
  --with pytest==8.3.3 --with pytest-asyncio==0.24.0 \
  python -m pytest -q
```

Run the AI model settings unit and environment/Compose integration tests:

```bash
python3 -m pytest -q \
  tests/test_settings.py \
  tests/test_ai_gateway.py \
  tests/test_ai_settings_integration.py
```

Run the focused Starity merge tests for graph grounding, authentication,
payment tampering and replay, migrations, deletion, voice sessions, and UI
service contracts:

```bash
python3 -m pytest -q tests/test_starity_merge_integration.py
```

Run the focused Brain, Career DNA, voice, and centralized UI hardening tests:

```bash
python3 -m pytest -q \
  tests/test_brain_hardening.py \
  tests/test_career_dna_hardening.py \
  tests/test_career_dna_internal_auth.py \
  tests/test_voice_hardening.py \
  tests/test_starity_mobile_browser.py
```

Run the live Starity race and migration tests against Docker PostgreSQL:

```bash
docker compose up -d postgres
set -a; source .env; set +a
POSTGRES_HOST=127.0.0.1 POSTGRES_PORT=${POSTGRES_HOST_PORT:-5435} \
RUN_POSTGRES_INTEGRATION=1 python3 -m pytest -q \
  tests/test_starity_merge_integration.py \
  tests/test_brain_hardening.py \
  tests/test_career_dna_hardening.py
```

Run the focused AI safety, schema, provenance, and accounting unit tests:

```bash
python3 -m pytest -q \
  tests/test_ai_response_schemas.py \
  tests/test_ai_route_safety.py \
  tests/test_audit_grounding_contract.py \
  tests/test_auditor_provider_failure.py \
  tests/test_synthesis_grounding.py \
  tests/test_resume_runtime_quality_gate.py \
  tests/test_embedding_observability.py \
  tests/test_coaching_context_preservation.py \
  tests/test_deletion_privacy.py
```

Run the focused Career DNA profile adapter tests:

```bash
python3 -m pytest -q tests/test_profile_reader.py
```

Run the CV-to-Career-DNA correlation and no-data-loss tests:

```bash
python3 -m pytest -q \
  tests/test_cv_correlation.py \
  tests/test_resume_ingestion_lossless.py \
  tests/test_profile_reader.py \
  tests/test_job_match_context.py \
  tests/test_fake_ai_correlation.py
```

Run the AI-first job-match guardrail and lightweight traceability tests:

```bash
python3 -m pytest -q tests/test_synthetic_validation.py
```

Run the focused, dependency-free Career DNA validation suite:

```bash
python3 -m pytest -q \
  tests/test_cv_correlation.py \
  tests/test_resume_ingestion_lossless.py \
  tests/test_profile_reader.py \
  tests/test_synthetic_validation.py
```

Run the live graph and upload-lock integration tests. These tests are skipped by
default and require Neo4j and Postgres to be running:

```bash
docker compose up -d neo4j postgres
set -a; source .env; set +a
RUN_NEO4J_INTEGRATION=1 RUN_NEO4J_INTEGRATION_TESTS=1 \
python3 -m pytest -q \
  tests/test_profile_integration.py \
  tests/test_resume_ingestion_lossless.py \
  tests/test_embedding_observability.py \
  tests/test_discovery_pipeline.py \
  tests/test_neo4j_schema.py
```

Run the live Postgres semantic-memory replacement test. It verifies that a new
resume replaces stale resume-derived facts in one transaction and rolls back the
whole replacement if any write fails:

```bash
docker compose up -d postgres
set -a; source .env; set +a
POSTGRES_HOST=127.0.0.1 POSTGRES_HOST_PORT=${POSTGRES_HOST_PORT:-5435} \
RUN_POSTGRES_INTEGRATION=1 RUN_NEO4J_INTEGRATION=1 \
python3 -m pytest -q \
  tests/test_semantic_memory.py \
  tests/test_job_api_privacy.py \
  tests/test_deletion_privacy.py
```

Run generation, embedding, Career DNA, and Brain components over a real local
HTTP socket (no paid API calls; Brain integration requires Python 3.10+):

```bash
RUN_AI_GATEWAY_INTEGRATION=1 RUN_AI_SERVICE_INTEGRATION=1 \
uv run --isolated --python 3.12 \
  --with-requirements brain_api/requirements.txt \
  --with-requirements career_dna_service/requirements.txt \
  --with pytest==8.3.3 --with pytest-asyncio==0.24.0 \
  python -m pytest -q \
  tests/test_ai_gateway_integration.py \
  tests/test_ai_service_integration.py \
  tests/test_brain_ai_integration.py
```

Run the Python 3.12 container smokes. These cover Brain paths skipped by a
Python 3.9 host and assert distinct task-model routing:

```bash
docker compose build brain_api career_dna_service
docker run --rm \
  career-intelligence-platform-brain_api \
  python -m test_support.container_smoke brain
docker run --rm \
  career-intelligence-platform-career_dna_service \
  python -m test_support.container_smoke career
```

Run the browser test. This test is skipped by default and requires Playwright:

```bash
python3 -m pip install playwright
python3 -m playwright install chromium
RUN_BROWSER_TESTS=1 python3 -m pytest -q \
  tests/test_profile_browser.py \
  tests/test_ui_security.py
```

The additive Starity UI has its own mocked browser contract test:

```bash
RUN_BROWSER_TESTS=1 python3 -m pytest -q tests/test_starity_browser.py
```

Run the real UI against Docker and the local deterministic test provider. Start
the test provider, recreate the APIs with its configuration, then run Playwright:

```bash
FAKE_AI_API_KEY=integration-key \
FAKE_AI_INSPECTION_TOKEN=local-e2e-inspection \
python3 -m test_support.fake_ai_server --host 0.0.0.0 --port 8099 &
FAKE_AI_PID=$!

AI_PROVIDER=openai_compatible \
AI_API_KEY=integration-key \
AI_BASE_URL=http://host.docker.internal:8099/v1 \
AI_INPUT_COST_PER_MILLION=1 \
AI_OUTPUT_COST_PER_MILLION=2 \
AI_MODEL_DEFAULT=fake-default-model \
AI_MODEL_TRIAGE=fake-triage-model \
AI_MODEL_REASONING=fake-reasoning-model \
AI_MODEL_FRONTIER=fake-frontier-model \
AI_MODEL_MATCHING=fake-matching-model \
AI_MODEL_EXTRACTION=fake-extraction-model \
AI_MODEL_SYNTHESIS=fake-synthesis-model \
AI_MODEL_AUDIT=fake-audit-model \
AI_MODEL_RECRUITER=fake-recruiter-model \
AI_MODEL_DISCOVERY=fake-discovery-model \
AI_MODEL_BEHAVIORAL=fake-behavioral-model \
AI_MODEL_JOB_GENERATION=fake-job-generation-model \
EMBEDDING_PROVIDER=openai_compatible \
EMBEDDING_API_KEY=integration-key \
EMBEDDING_BASE_URL=http://host.docker.internal:8099/v1 \
EMBEDDING_MODEL=fake-embedding-model \
EMBEDDING_DIMENSIONS=1536 \
NEO4J_VECTOR_DIMENSIONS=1536 \
SERPAPI_KEY= \
docker compose up -d --build --force-recreate career_dna_service brain_api brain_ui

RUN_FULL_STACK_BROWSER_TESTS=1 \
TEST_PROVIDER_INSPECTION_TOKEN=local-e2e-inspection \
EXPECTED_TEST_PROVIDER=openai_compatible \
EXPECTED_MATCH_MODEL=fake-matching-model \
python3 -m pytest -q tests/test_full_stack_browser.py

# Repeat the same full UI matrix through Anthropic Messages.
AI_PROVIDER=anthropic \
AI_API_KEY=integration-key \
AI_BASE_URL=http://host.docker.internal:8099 \
AI_INPUT_COST_PER_MILLION=1 \
AI_OUTPUT_COST_PER_MILLION=2 \
AI_MODEL_DEFAULT=fake-default-model \
AI_MODEL_TRIAGE=fake-triage-model \
AI_MODEL_REASONING=fake-reasoning-model \
AI_MODEL_FRONTIER=fake-frontier-model \
AI_MODEL_MATCHING=fake-matching-model \
AI_MODEL_EXTRACTION=fake-extraction-model \
AI_MODEL_SYNTHESIS=fake-synthesis-model \
AI_MODEL_AUDIT=fake-audit-model \
AI_MODEL_RECRUITER=fake-recruiter-model \
AI_MODEL_DISCOVERY=fake-discovery-model \
AI_MODEL_BEHAVIORAL=fake-behavioral-model \
AI_MODEL_JOB_GENERATION=fake-job-generation-model \
EMBEDDING_PROVIDER=openai_compatible \
EMBEDDING_API_KEY=integration-key \
EMBEDDING_BASE_URL=http://host.docker.internal:8099/v1 \
EMBEDDING_MODEL=fake-embedding-model \
EMBEDDING_DIMENSIONS=1536 \
NEO4J_VECTOR_DIMENSIONS=1536 \
SERPAPI_KEY= \
docker compose up -d --no-build --force-recreate career_dna_service brain_api

RUN_FULL_STACK_BROWSER_TESTS=1 \
TEST_PROVIDER_INSPECTION_TOKEN=local-e2e-inspection \
EXPECTED_TEST_PROVIDER=anthropic \
EXPECTED_MATCH_MODEL=fake-matching-model \
python3 -m pytest -q tests/test_full_stack_browser.py

# Restore normal .env configuration, then stop the test provider.
docker compose up -d --no-build --force-recreate career_dna_service brain_api
kill "$FAKE_AI_PID"
```

The fake provider binds to all host interfaces only so Docker Desktop containers
can reach it. Run this deterministic test server only on a trusted development
machine, keep both test secrets private, and stop it immediately after the test.
Its captured-prompt `/requests` endpoint rejects callers without the dedicated
inspection token.

This full-stack browser test does not mock `fetch` or inject a job into the page.
It executes each aligned and unrelated resume workflow from sign-in onward in a
fresh desktop or mobile page, triggers AI job discovery, verifies the Brain score
and evidence coverage persisted before the user asks for a detailed match, and
opens the live 11-dimension Brain match. It requires the two reports to diverge
(`50 / Weak` with 57% evidence coverage versus `13 / Weak` for an unrelated CV
with the deterministic provider). For the backend resume it also verifies a
multi-turn AI Mentor session, role/type-specific interview questions, AI critique
of the submitted answer, and the audited career-path, salary, and alternate-path
roadmap. It calls the public erasure endpoint, verifies that every person-scoped
graph node and relational row is gone, and only then runs a direct cleanup
finalizer. It writes validated provider screenshots to
`testruns/provider-portability/`.

Each browser scenario also uploads the same resume a second time through the
visible Resume UI. The test requires snapshot reuse without another extraction
call and asserts that both nodes and relationships in the person's reachable
Neo4j graph are unchanged. Every UI selection receives a server-issued order;
same-tab uploads are serialized, account switches cancel pending work, and stale
orders from another tab or device cannot overwrite the newest accepted resume.
Pending filenames remain separate from the last committed filename, and committed
filename updates are monotonic by server upload order. A failed queued selection or
delayed lower-order response is therefore never displayed as the current resume. After
the original discovery/coaching workflow, the test uploads the other test resume,
requires zero stale resume nodes and relationships at that intermediate state,
restores the original resume, requires the complete graph counts to return to
their baseline, and reselects that same file through the same input control. The
live graph integration test also verifies atomic changed-resume replacement,
rollback, concurrent snapshot safety, and cleanup of markerless v1 resume records
rather than retaining duplicate historical subgraphs. A focused concurrency test
runs simultaneous uploads with reversed AI completion and requires the highest
reserved order to remain current, while same-fingerprint concurrency produces only
one graph commit. Embedding writes carry the committed fingerprint and upload order
and run under the same cross-process person guard as graph replacement. The live
lock test holds a Role lock across the Person marker update and verifies that an
older provider result cannot cross that commit or overwrite the current vector.

The browser test writes its Career DNA match screenshot to `testruns/browser-career-dna-ai-match.png`.

The integration and browser tests are opt-in so the normal suite stays fast and does not fail on machines without Neo4j or browser dependencies.

Paid-provider discovery tests are never enabled implicitly. To run them against
the provider selected in `.env` and a live Neo4j instance:

```bash
RUN_PAID_AI_TESTS=1 python3 -m pytest -q tests/test_discovery_pipeline.py
```

Run the opt-in real-model quality gate before changing providers or models. It
compares aligned and unrelated resumes repeatedly, checks score ordering and
variance, and incurs paid API usage:

```bash
RUN_PAID_AI_QUALITY_TESTS=1 PAID_AI_QUALITY_RUNS=3 \
python3 -m pytest -q tests/test_paid_model_quality.py
```

For the release-grade paid gate, start the full Docker stack with the provider
and model under evaluation, then run resume upload, graph correlation, repeated
audited matching, multi-turn coaching, cost checks, and privacy cleanup together:

```bash
RUN_PAID_AI_E2E_QUALITY_TESTS=1 PAID_AI_QUALITY_RUNS=3 \
python3 -m pytest -q tests/test_paid_end_to_end_quality.py
```

This gate incurs provider charges and is never enabled by the default suite.

## Docs

- [Quickstart](docs/quickstart.md) — first run, résumé ingest, first invoke
- [Infrastructure & Deployment](INFRASTRUCTURE.md) — AWS account and credentials, the manual deploy procedure (and why `terraform apply` alone does not deploy), secrets, scaling
- [API Reference](docs/api.md) — all endpoints and schemas, the public URL mapping through CloudFront, and the voice/ElevenLabs bridge
- [Architecture README](docs/architecture/README.md) — diagrams, runtime topology, AI-first system architecture
- [Component Design README](docs/component-design/README.md) — component-level and low-level design
- [Architecture Notes](docs/architecture.md) — original system design, agents, privacy model, résumé ingestion pipeline and its limits, voice pipeline, LLM provider traps
- [Build Phases](docs/phases.md) — what's done, what's next
