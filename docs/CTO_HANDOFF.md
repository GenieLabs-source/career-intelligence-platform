# Starity-Merged Integration Handoff

## Scope

This branch integrates the colleague repository
`GenieLabs-source/Starity-Merged`, source branch
`AI-Coach-Career-Intelligence-Integrated`, into the optimized
`career-dna-release` line.

The integration branch was created from the current `career-dna-release` commit.
It does not replace that release with the colleague repository's older main
tree.

## Architecture

```text
Browser UI :3000
  |-- canonical index.html
  |     |-- Career DNA API :8001
  |     `-- Brain API :8000
  |
  `-- additive coach/roadmap/pricing/settings/signup pages
        |-- Brain API :8000
        `-- Voice session handoff through Brain

Brain API :8000
  |-- existing orchestrator, agents, auditor, synthesis
  |-- imported coaching, plans, follow-ups, billing, entitlements, storage
  |-- shared provider-neutral ai_gateway
  |-- PostgreSQL :5432 (host :5435)
  |-- Redis :6379
  `-- Career DNA client

Career DNA API :8001
  |-- resume/discovery ingestion
  |-- canonical Neo4j graph
  |-- consent and erasure barrier
  `-- shared provider-neutral ai_gateway

Voice service :8002
  |-- ElevenLabs browser transport (default)
  |-- optional Google server STT/TTS adapter
  |-- opaque Redis-backed sessions
  `-- Brain streaming bridge
```

## Ownership Rules

### Career DNA

Neo4j Career DNA is the profile authority. Coaching, plans, and voice load the
canonical narrative server-side. A client may still send the legacy
`career_dna_summary` field for wire compatibility, but Brain ignores it for
grounding.

The imported Postgres `profiles` authority and `/brain/profile` endpoints were
removed. Data that does not fit the typed canonical model must be retained in
the existing additional/miscellaneous structures rather than dropped.

### AI

All generation uses `ai_gateway` and the `AI_PROVIDER`, `AI_BASE_URL`, and
`AI_MODEL_*` settings. Imported coaching calls are adapted to Brain's existing
cost reservation, latency deadline, output audit, and usage accounting path.

Changing model vendors does not change application APIs. The tested adapters
are Anthropic Messages and OpenAI-compatible Chat Completions.

### Identity

Brain uses provider-neutral OIDC settings:

```dotenv
AUTH_ISSUER=
AUTH_JWKS_URL=
AUTH_AUDIENCE=
```

All three are required outside development. Development may use
`X-Person-Id`; staging and production fail closed. Internal voice calls use
separate shared secrets and may access only explicitly internal-enabled routes.

The additive static pages use `ui/starity-api.js` as their centralized service
URL and bearer-token client. Production still needs an OIDC login/token-issuance
flow that supplies a verified access token to that client. The optimized
`index.html` remains the canonical default entry point. Imported profile, resume,
and analytics fixture pages require `?demo=1`; normal navigation redirects to the
canonical report.

## Imported Capabilities

- Memory-aware text coaching and conversation sessions
- Structured career plans and plan status updates
- Consented follow-up scheduling and WhatsApp provider adapters
- Razorpay plans, verification, entitlements, and usage limits
- R2 document pointers and presigned upload/download support
- Voice sessions, ElevenLabs bridge, optional Google STT/TTS adapter
- Additive coach, roadmap, profile, analytics, pricing, settings, signup, and
  landing pages
- AI-guided discovery that retains exact onboarding answers as canonical
  `AdditionalEvidence` instead of dropping fields outside the typed graph model

## Compatibility and Hardening

### Database Migrations

Brain applies ordered SQL migrations from `infra/postgres/migrations/`.
`schema_migrations` records filename, SHA-256 checksum, and applied time under a
PostgreSQL advisory lock. New migrations run transactionally; a changed
checksum for an applied migration stops startup.

The release keeps one payment idempotency migration and one object-deletion
migration. Duplicate local drafts were consolidated before release.

### Payments

Razorpay order/payment metadata is verified against the provider before plan
activation. Advisory locks and unique identifiers prevent concurrent replay.
The privacy-safe activation ledger retains hashed subject identity so deleting
an account does not make an old payment reusable.

### Deletion

Brain's coordinated deletion flow:

1. establishes the durable Career DNA write barrier;
2. deletes all person-scoped object prefixes;
3. schedules a delayed sweep after outstanding presigned URLs expire;
4. erases person-scoped Redis usage and voice records;
5. delegates canonical graph and relational erasure to Career DNA.

The original canonical UI and additive Settings page both call Brain's
coordinated endpoint. Direct Career DNA erasure remains an internal component of
that orchestration.

### Voice

The browser receives a random opaque session token, not a person id encoded in
a token. Redis stores the token-to-person mapping with a TTL. Ending a call
revokes that token and creates a durable usage-finalization record; a background
worker retries Brain delivery with session-idempotent accounting.

ElevenLabs remains the browser default. The Google adapter is opt-in and needs a
server-managed browser/audio transport before it can replace ElevenLabs.

## Health and Readiness

- `/health` is the Docker process-health contract for Brain and Career DNA.
- `/ready` is a diagnostic dependency/configuration gate.
- Optional coaching, auth, storage, and voice configuration cannot prevent the
  optimized core services from starting in development.
- Voice has its own readiness check.

## Local Run

```bash
cp .env.example .env
docker compose up --build -d
docker compose ps
```

Open:

- UI: `http://localhost:3000`
- Brain docs: `http://localhost:8000/docs`
- Career DNA docs: `http://localhost:8001/docs`
- Voice health: `http://localhost:8002/health`
- PostgreSQL: `localhost:5435`
- Neo4j Browser: `http://localhost:7474`

## Release Validation

Run the Python 3.12 gate:

```bash
uv run --python 3.12 python -m pytest -q
```

Run focused merge checks:

```bash
uv run --python 3.12 python -m pytest -q \
  tests/test_starity_merge_integration.py
```

Run canonical and additive browser contracts:

```bash
RUN_BROWSER_TESTS=1 uv run --python 3.12 python -m pytest -q \
  tests/test_profile_browser.py \
  tests/test_ui_security.py \
  tests/test_starity_browser.py
```

The root `README.md` contains the live PostgreSQL and full Docker browser matrix
commands, including deterministic runs through both AI wire protocols.

## Production Activation Items

- Connect the production identity provider and token-issuance flow to
  `ui/starity-api.js`, then validate subject-to-person binding on every page.
- Configure and validate live Razorpay webhooks.
- Configure R2 and lifecycle/retention policy.
- Configure ElevenLabs and the three distinct internal/bridge/session secrets.
- Enable follow-up scheduling only after WhatsApp consent and provider
  configuration are validated.
- Keep paid-model quality tests as a separate release gate; deterministic tests
  prove contracts and correlation, not vendor model quality.
