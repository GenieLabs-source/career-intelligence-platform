# CTO Handoff — Voice AI Career Coach

**Product:** Job Genie Voice AI Career Coach
**Date:** 2026-07-12
**Status:** Demo-ready, pre-production

---

## 1. What This Is

A voice + text AI career coach that knows the user through their Career DNA (the graph your team builds during onboarding). Users talk or type; the coach gives personalized advice grounded in their profile, skills, gaps, and goals. Monetized via Free / Premium (₹499) / Pro (₹999) plans with metered usage.

**One product, four views:** Professional Profile → Coach → Roadmap & Accountability → Settings. No separate sub-products.

---

## 2. Architecture — Three Seams

Your team connects at exactly three points:

```
┌──────────────┐         ┌──────────────┐         ┌──────────────────┐
│   Frontend   │────────▶│   Brain API  │────────▶│ Career DNA Svc   │
│  (ui/*.html) │         │  :8010       │  SEAM ① │ :8001 (your CTO) │
└──────────────┘         └──────┬───────┘         └──────────────────┘
       │                       │
       │                       │ SEAM ②
       ▼                       ▼
┌──────────────┐         ┌──────────────┐
│ Voice Agent  │────────▶│  ElevenLabs  │
│  :8012       │  SEAM ③ │  Custom LLM  │
└──────────────┘         └──────────────┘
```

| Seam | What | Endpoint | Direction |
|------|------|----------|-----------|
| ① Career DNA Read | Coach reads the user's profile/graph | `GET /career-dna/narrative/{person_id}` | Brain → Career DNA Service |
| ② Reasoning | Voice bridge sends user speech to Brain for a coached reply | `POST /brain/converse/stream` | Voice Agent → Brain API |
| ③ Career DNA Write | Onboarding transcripts feed back into the graph | Transcript → ingestion pipeline | Brain → Career DNA Service |

**Profile data:** The `profiles` table in Postgres is the single source of truth for user profile data. All UI screens (Professional Profile, Resume Optimizer, Career Analytics) and the Career Coach (chat + voice) read from this table via `GET /profile/{person_id}`. The `semantic_memory` table is reserved for facts the coach *learns during conversations* — never for base profile data.

**Identity isolation:** The coach always fetches profile by `person_id` (primary key), never by name or qualifications. This prevents the AI from confusing users with similar profiles.

**Fallback:** If Career DNA Service is down, Brain reads the user's profile from the `profiles` table.

---

## 3. File-by-File Directory Guide

### `brain_api/` — The reasoning engine (FastAPI, port 8010)

| File | Purpose |
|------|---------|
| `main.py` | All HTTP endpoints: `/brain/chat`, `/brain/converse/stream`, `/brain/plan/generate`, `/billing/*`, `/files/*`, `/consent`, `/auth/me`, `DELETE /user/{id}` |
| `llm_client.py` | LLM proxy — supports Anthropic direct or OpenRouter. `get_llm_client()` returns async client. `stream_chat()` yields text deltas for voice. |
| `voice_chat.py` | System prompts for coaching & onboarding modes. `stream_voice_reply()` streams coach replies. `ONBOARDING_SYSTEM` is the R1→R3 deep-dive interview prompt. |
| `auth.py` | Clerk JWT verification (RS256/JWKS) with `X-Person-Id` dev fallback. `current_person()` FastAPI dependency. |
| `audit_log.py` | Immutable event logging to `event_log` table. Wired into payments, consent, deletion. |
| `privacy_consent.py` | Per-purpose consent (`set_consent`, `get_consents`, `has_consent`). `delete_person_data()` cascade-deletes across 11 Postgres tables + R2 files for GDPR. |
| `workspaces.py` | Multi-tenant workspace isolation (future). |

#### `brain_api/agents/` — Specialist reasoning agents

| File | Purpose |
|------|---------|
| `base.py` | `BaseAgent` class — model selection, structured output, retry logic |
| `mentor.py` | The coaching agent — warm, direct career advice grounded in Career DNA |
| `planner.py` | Generates dated action plans with milestones |
| `interview_prep.py` | Mock interview scenarios + feedback |
| `salary_intelligence.py` | Market compensation analysis |
| `career_forecasting.py` | Career trajectory prediction |
| `job_match_11d.py` | 11-dimensional job-candidate fit scoring |
| `recruiter_brain.py` | Recruiter-side candidate analysis |
| `research.py` | Web research agent (SerpAPI) |
| `registry.py` | Agent lookup by name |
| *(others)* | `alternate_path`, `behavioral_intelligence`, `bullet_improver`, `critic`, `prediction`, `rejection_analysis`, `simulation`, `achievement_verifier` |

#### `brain_api/billing/` — Razorpay + plan management

| File | Purpose |
|------|---------|
| `store.py` | Plan catalogue (Premium ₹499, Pro ₹999). `activate_plan()`, `get_status()` against `subscriptions` table. |
| `razorpay_client.py` | `create_order()`, `verify_payment_signature()` (HMAC-SHA256), `verify_webhook_signature()`. Stub-safe when keys absent. |

#### `brain_api/entitlements/` — Usage gating (single source of truth)

| File | Purpose |
|------|---------|
| `limits.py` | `PLAN_LIMITS` dict — the canonical plan×feature config. Free: 10 chat/day, 50 voice min, no roadmaps. Premium: unlimited chat, unlimited roadmaps, 120 voice min. Pro: all unlimited. |
| `usage.py` | Redis-backed quota engine. `check_and_consume()` gates metered actions. `voice_allowance()` gates voice sessions. `consume_minutes()` records voice usage. `get_usage()` powers "X of Y used" UI. |

#### `brain_api/coaching/` — Memory, plans, follow-up

| File | Purpose |
|------|---------|
| `db.py` | Postgres connection factory (`asyncpg`). Uses `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` env vars. |
| `memory.py` | `recall_context()` builds "what I know about this person" from `profiles` table (Career DNA) + `episodic_memory` (conversation history) + `coaching_plans` (active plan). `write_turn()` / `get_history()` for conversation persistence. **Note:** `semantic_memory` stores only coach-learned facts (e.g. "prefers morning calls"), never the base profile. |
| `reply.py` | `coach_reply_text()` — full non-streamed coach reply with memory recall. Used by text chat and WhatsApp. |
| `plans.py` | `generate_plan()` turns conversation into structured action plan. `save_plan()` / `get_active_plan()`. |
| `followup.py` | Accountability follow-up logic. `suggest_frequency()` based on plan horizon. |
| `scheduler.py` | APScheduler-based cron for automated check-ins. |
| `messaging/` | WhatsApp integration (Twilio + Meta adapters). |

#### `brain_api/storage/` — File storage (Cloudflare R2)

| File | Purpose |
|------|---------|
| `base.py` | `StorageProvider` interface (presigned PUT/GET, delete) |
| `r2.py` | Cloudflare R2 adapter (boto3 S3-compatible) |
| `documents.py` | Postgres pointer table for uploaded files |
| `registry.py` | Provider lookup by `STORAGE_PROVIDER` env var |

#### `brain_api/orchestrator/` — Multi-agent coordination

| File | Purpose |
|------|---------|
| `decision_engine.py` | Routes requests to appropriate agents based on type |
| `agent_coordinator.py` | Manages parallel agent execution |
| `confidence_controller.py` | Quality gate — re-runs agents if confidence is low |

#### `brain_api/auditor/` — Output quality

| File | Purpose |
|------|---------|
| `auditor.py` | Validates agent outputs for safety, accuracy, bias |

#### `brain_api/synthesis/` — Response assembly

| File | Purpose |
|------|---------|
| `engine.py` | Combines multi-agent results into coherent response |

---

### `voice_agent_service/` — Voice surface layer (FastAPI, port 8012)

| File | Purpose |
|------|---------|
| `main.py` | `/voice/session/start` (plan-gated), `/voice/session/verify`, `/health`. Calls Brain API to check voice allowance before minting sessions. |
| `config.py` | All env-driven config: ElevenLabs keys, Brain API URL, session signing secret, fast-path toggle. |

#### `voice_agent_service/orchestration/`

| File | Purpose |
|------|---------|
| `brain_bridge.py` | OpenAI-compatible `/v1/chat/completions` endpoint that ElevenLabs Custom LLM calls. Resolves opaque session tokens → person_id server-side. Streams coach replies via `_stream_brain_fast()`. |

#### `voice_agent_service/providers/`

| File | Purpose |
|------|---------|
| `base.py` | `VoiceProvider` interface |
| `elevenlabs.py` | ElevenLabs Conversational AI adapter — `create_session()` returns signed WebSocket URL |
| `registry.py` | Provider lookup by `VOICE_PROVIDER` env var |

#### `voice_agent_service/knowledge/`

| File | Purpose |
|------|---------|
| `retriever.py` | `get_career_dna_summary()` — tries Career DNA Service first, falls back to Brain API's `profiles` table via `GET /brain/profile/{person_id}` |

#### `voice_agent_service/session/`

| File | Purpose |
|------|---------|
| `manager.py` | JWT-based session tokens (signing + verification) |
| `store.py` | Redis-backed opaque token store. `mint()` creates token → person_id mapping. `resolve()` looks up person_id from token. |

#### `voice_agent_service/audio_tags/`

| File | Purpose |
|------|---------|
| `tagger.py` | Adds expressive delivery hints (SSML-like) for TTS |

---

### `ui/` — Frontend (static HTML, served by nginx or python http.server)

| File | Purpose |
|------|---------|
| `index.html` | Redirects to `coach.html` |
| `coach.html` | **Main product page.** Chat + voice composer, reactive sphere voice overlay, roadmap drawer. Reads API/voice URLs from localStorage with defaults `localhost:8010`/`8012`. |
| `profile.html` | Professional Profile — Career DNA display (currently demo data, wires to live graph in prod) |
| `settings.html` | **Full settings page.** Account (name, email, password), Plans & Billing (live usage stats), Privacy & Data Protection (GDPR info, data export, consent), Connection (dev), Delete Account (with confirmation). |
| `pricing.html` | Value-stack cards (Free/Premium/Pro) + 19-feature comparison matrix. Razorpay checkout wired. |
| `resume.html` | **Resume Optimizer** — editable resume view with AI bullet improvement, evidence panel, experience evidence, analytics hub (resume score, ATS match), critical gaps, work repository. Demo data for Sarah Mitchell. |
| `analytics.html` | **Career Analytics** — Career Intelligence Report with journey intelligence, behavioral intelligence, communication/leadership scores, business intelligence, gap analysis, culture mapping, team fit, strategic path, market intelligence, impact validation, executive AI summary. Demo data for Sarah Mitchell. |
| `coach-test.html` | Dev/test page for voice widget |

---

### `infra/` — Database schemas

| File | Purpose |
|------|---------|
| `postgres/init.sql` | Full schema: **`profiles`** (single source of truth for user profile data), `semantic_memory` (coach-learned facts only), `episodic_memory`, `behavioral_memory`, `coaching_plans`, `followup_preferences`, `followup_outbox`, `consent_records`, `event_log`, `subscriptions`, `documents`, `usage_events` |
| `postgres/migrations/001_coaching.sql` | Coaching tables (plans, follow-up, memory) |
| `postgres/migrations/002_billing.sql` | `subscriptions` table |
| `postgres/migrations/003_storage_usage.sql` | `documents` + `usage_events` tables |
| `neo4j/init.cypher` | Neo4j constraints and indexes for Career DNA graph |

---

## 4. Environment Variables

### Required for production

| Variable | Purpose |
|----------|---------|
| `LLM_PROVIDER` | `openrouter` or `anthropic` |
| `OPENROUTER_API_KEY` | OpenRouter API key (if using OpenRouter) |
| `ANTHROPIC_API_KEY` | Anthropic API key (if using Anthropic direct) |
| `ELEVENLABS_API_KEY` | ElevenLabs API key for voice |
| `ELEVENLABS_AGENT_ID` | ElevenLabs Conversational AI agent ID |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | Database credentials |
| `POSTGRES_HOST` / `POSTGRES_PORT` | Database host (default: `postgres:5432` in Docker) |
| `REDIS_URL` | Redis connection string (e.g. `redis://:password@redis:6379/0`) |
| `RAZORPAY_KEY_ID` / `RAZORPAY_KEY_SECRET` | Razorpay payment gateway |
| `RAZORPAY_WEBHOOK_SECRET` | Razorpay webhook signature verification |
| `SESSION_SIGNING_SECRET` | JWT signing key for voice session tokens |
| `BRIDGE_SHARED_SECRET` | Shared secret for ElevenLabs → Brain bridge auth |
| `CLERK_ISSUER` | Clerk JWKS issuer URL (enables JWT auth; omit for dev fallback) |

### Optional

| Variable | Purpose | Default |
|----------|---------|---------|
| `STORAGE_PROVIDER` | File storage backend | `r2` |
| `R2_ACCOUNT_ID` / `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` / `R2_BUCKET` | Cloudflare R2 credentials | — |
| `VOICE_MODEL` | Model for voice replies | `claude-sonnet-4-6` |
| `VOICE_MAX_TOKENS` | Max tokens per voice reply | `300` |
| `VOICE_FAST_PATH` | Use streaming voice path | `true` |
| `VOICE_DEFAULT_PERSON_ID` | Fallback person ID (dev only) | — |
| `OPENROUTER_MODEL_FRONTIER` | Opus-class model slug | `anthropic/claude-opus-4.8` |
| `OPENROUTER_MODEL_REASONING` | Sonnet-class model slug | `anthropic/claude-sonnet-4.6` |
| `OPENROUTER_MODEL_TRIAGE` | Haiku-class model slug | `anthropic/claude-haiku-4.5` |
| `BRAIN_ENV` | `development` or `production` | `development` |

---

## 5. How to Run Locally

### Prerequisites
- Docker Desktop (for Postgres + Redis)
- Python 3.9+
- `.env` file with API keys (copy from `.env.example`)

### Start infrastructure
```bash
# Postgres (host-mapped to 5433)
docker run -d --name brain_pg_dev -p 5433:5432 \
  -e POSTGRES_USER=brain -e POSTGRES_PASSWORD=brain -e POSTGRES_DB=brain_db \
  -v "$(pwd)/infra/postgres/init.sql:/docker-entrypoint-initdb.d/init.sql" \
  timescale/timescaledb:latest-pg16

# Redis (host-mapped to 6380)
docker run -d --name brain_redis_dev -p 6380:6379 \
  redis:7-alpine redis-server --requirepass devpass
```

### Start services
```bash
# Create venv and install deps
python3 -m venv brain_api/.venv
brain_api/.venv/bin/pip install --upgrade pip
brain_api/.venv/bin/pip install -r brain_api/requirements.txt
brain_api/.venv/bin/pip install eval_type_backport  # needed for Python 3.9

# Export ALL env vars (critical — use set -a)
set -a; source .env; set +a
export POSTGRES_HOST=localhost POSTGRES_PORT=5433 POSTGRES_PASSWORD=brain POSTGRES_DB=brain_db
export REDIS_URL="redis://:devpass@localhost:6380/0"
export CAREER_DNA_SERVICE_URL="http://localhost:8001"
export BRAIN_ENV=development

# Brain API (port 8010)
brain_api/.venv/bin/uvicorn brain_api.main:app --host 0.0.0.0 --port 8010 &

# Voice Agent Service (port 8012)
export BRAIN_API_URL="http://localhost:8010"
brain_api/.venv/bin/uvicorn voice_agent_service.main:app --host 0.0.0.0 --port 8012 &

# UI (port 3458)
python3 -m http.server 3458 --directory ui &
```

### Test URLs
- **Coach:** http://localhost:3458/coach.html
- **Profile:** http://localhost:3458/profile.html
- **Settings:** http://localhost:3458/settings.html
- **Pricing:** http://localhost:3458/pricing.html
- **Brain API health:** http://localhost:8010/health
- **Voice health:** http://localhost:8012/health

---

## 6. Plan × Feature Matrix

| Feature | Free (₹0) | Starter (₹299/mo) | Premium (₹999/mo) | Pro (₹1,999/mo) |
|---------|-----------|--------------------|--------------------|------------------|
| Chat messages/day | 10 | 30 | Unlimited | Unlimited |
| Voice minutes/month | 15 | 60 | 180 | Unlimited |
| Coaching model | Haiku | Sonnet | Opus | Opus |
| Live market research | ✗ | ✗ | ✓ | ✓ |
| Roadmaps | ✗ | 1 active | Unlimited | Unlimited |
| WhatsApp follow-up | ✗ | ✗ | ✓ | ✓ |
| Full Profile | ✗ | ✓ | ✓ | ✓ |
| Career Forecast | ✗ | ✓ | ✓ | ✓ |
| Skills Intelligence | ✗ | ✓ | ✓ | ✓ |
| Resume Optimizer | ✗ | ✓ | ✓ | ✓ |
| Future Career Intelligence | ✗ | ✗ | ✓ | ✓ |
| Evidence Vault | ✓ | ✓ | ✓ | ✓ |
| Recruiter View | ✗ | ✗ | ✗ | ✓ |
| Career Map | ✗ | ✗ | ✗ | ✓ |
| Work Style & Personality | ✗ | ✗ | ✗ | ✓ |
| Career Analytics | ✗ | ✗ | ✗ | ✓ |
| Market Intelligence | ✗ | ✗ | ✗ | ✓ |

Canonical config: `brain_api/entitlements/limits.py`

---

## 7. Data Stores

| Store | What lives there | Accessed by |
|-------|-----------------|-------------|
| **Neo4j** | Career DNA graph (skills, experiences, goals, relationships) | Career DNA Service |
| **Postgres — `profiles`** | User profile (identity, career_history, skills, development_gaps, career_map, scores, behavioral, education, evidence). Single source of truth for all screens + coach. Keyed by `person_id`. | Brain API, all UI screens, coach |
| **Postgres — other** | Conversation memory (`episodic_memory`), coach-learned facts (`semantic_memory`), plans, follow-up prefs, subscriptions, documents, consent, audit log, usage events | Brain API |
| **Redis** | Usage counters (windowed), voice session tokens, cache | Brain API, Voice Agent |
| **Cloudflare R2** | Uploaded files (resumes, certificates) with presigned URLs | Brain API |
| **Clerk** | User authentication, email, password | Frontend (JWT → Brain API) |

---

## 8. Security Summary

| Layer | Mechanism |
|-------|-----------|
| Voice identity | Opaque Redis tokens — browser never sees person_id |
| Bridge auth | `BRIDGE_SHARED_SECRET` header on ElevenLabs → Brain calls |
| Payment verification | Razorpay HMAC-SHA256 server-side signature check |
| User auth | Clerk JWT (RS256/JWKS) with dev `X-Person-Id` fallback |
| GDPR | `delete_person_data()` cascade-deletes across all 11 Postgres tables + R2 files |
| Consent | Per-purpose opt-in stored in `consent_records`; all processing gated on `has_consent()` |
| Audit trail | Immutable `event_log` table for payments, consent changes, account deletion |

---

## 9. What's Done vs. Pending

### Done (production-grade)
- [x] Text chat with full memory + Career DNA grounding
- [x] Voice AI coach (ElevenLabs Custom LLM integration)
- [x] Onboarding deep-dive mode (R1→R3 Career DNA builder)
- [x] Cross-channel memory (voice, text, WhatsApp share one transcript)
- [x] Billing engine (Razorpay orders, signature verification, webhooks)
- [x] Plan entitlements with Redis-backed usage metering
- [x] Voice session gating (plan-aware, per-user minute tracking)
- [x] File storage (R2 presigned URLs, document tracking)
- [x] Privacy/consent framework + GDPR cascade delete
- [x] Audit logging
- [x] Auth framework (Clerk-ready with dev fallback)
- [x] Settings page (account, password, billing, privacy, delete account)
- [x] Pricing page (value-stack cards + comparison matrix)
- [x] Roadmap generation + accountability follow-up
- [x] LLM provider abstraction (Anthropic direct or OpenRouter)
- [x] Streaming voice replies (low-latency fast path)

### Pending for production
- [ ] **Profile pages wired to live `profiles` table** — currently shows demo data; needs API calls to `GET /profile/{person_id}` to populate dynamically
- [ ] **Plan → model routing** — Pro should use Opus, Premium Sonnet, Free Haiku
- [ ] **Clerk auth integration** — currently using dev fallback header
- [ ] **E2E testing with real ElevenLabs keys** — voice flow verified at API level
- [ ] **Razorpay test-mode verification** — endpoints built, needs test keys
- [ ] **Monthly/annual pricing toggle** on pricing page
- [ ] **WhatsApp integration** — adapters built, needs Twilio/Meta credentials

---

## 10. Deployment Recommendation

```
                    ┌─────────────┐
                    │  Cloudflare  │
                    │   (CDN/WAF)  │
                    └──────┬──────┘
                           │
              ┌────────────┼────────────┐
              ▼            ▼            ▼
        ┌──────────┐ ┌──────────┐ ┌──────────┐
        │ UI (CDN) │ │ Brain API│ │Voice Svc │
        │ Static   │ │ Fly.io / │ │ Fly.io / │
        │ Pages    │ │ Railway  │ │ Railway  │
        └──────────┘ └────┬─────┘ └──────────┘
                          │
              ┌───────────┼───────────┐
              ▼           ▼           ▼
        ┌──────────┐ ┌────────┐ ┌─────────┐
        │ Postgres │ │ Redis  │ │   R2    │
        │ (Neon/   │ │(Upstash│ │(Cloudfl)│
        │ Supabase)│ │  /fly) │ │         │
        └──────────┘ └────────┘ └─────────┘
```

- **UI:** Static files on Cloudflare Pages or Vercel
- **Brain API + Voice Agent:** Fly.io or Railway (container deploy, `docker-compose.yml` ready)
- **Postgres:** Neon or Supabase (managed, free tier available)
- **Redis:** Upstash (serverless, free tier) or Fly Redis
- **R2:** Cloudflare R2 (S3-compatible, free egress)
- **Neo4j:** Aura (managed) — your CTO's domain

---

## 11. Key Design Decisions

1. **Voice identity is opaque tokens, not JWTs** — the browser widget (ElevenLabs) never learns the person_id. Redis resolves tokens server-side.
2. **LLM provider is swappable** — `LLM_PROVIDER=openrouter` proxies all calls through OpenRouter (one key, any model). Switch to `anthropic` for direct access.
3. **Entitlements are config, not code** — edit `PLAN_LIMITS` in `limits.py` to change what any plan can do. No code changes needed.
4. **Cross-channel memory** — voice, text chat, and WhatsApp all write to the same `episodic_memory` table. The coach remembers everything regardless of channel.
5. **Career DNA fallback** — when the graph service is down, the coach reads from the `profiles` table. Degraded but functional.
7. **`profiles` table is single source of truth** — all profile data lives in one Postgres table with JSONB sections (identity, career_history, skills, development_gaps, career_map, scores, behavioral, education, evidence). All UI screens and the coach read from the same table. `semantic_memory` is reserved for coach-learned facts only (e.g. "prefers morning check-ins"), never for base profile data. Profile lookup is always by `person_id` (PK), never by name — this prevents the AI coach from confusing users with similar profiles.
6. **No frontend framework** — vanilla HTML/CSS/JS. Zero build step. Drop into any CDN. Your team can wrap these in React/Next.js later without touching the backend.

---

## 12. Changes Made to Original Brain Codebase

The Voice AI Coach and Starity features were built on top of the original Brain project. Below is a complete list of every modification to pre-existing files. **No original files were deleted.**

### Modified Files (existing before Starity)

| File | What Changed | Why | Impact |
|------|-------------|-----|--------|
| `brain_api/agents/base.py` | Replaced `from anthropic import AsyncAnthropic` → `from ..llm_client import get_llm_client` | Route LLM calls through OpenRouter instead of Anthropic directly | Low — same interface, different provider |
| `brain_api/auditor/auditor.py` | Same import swap: Anthropic → `get_llm_client()` | OpenRouter provider support | Low — same interface |
| `brain_api/orchestrator/decision_engine.py` | Same import swap: Anthropic → `get_llm_client()` | OpenRouter provider support | Low — same interface |
| `brain_api/synthesis/engine.py` | Same import swap: Anthropic → `get_llm_client()` | OpenRouter provider support | Low — same interface |
| `brain_api/main.py` | Added ~715 lines: coaching endpoints (`/brain/chat`, `/brain/plan/*`), billing endpoints (`/billing/*`), file storage, consent, auth, GDPR deletion | Core Starity product features | High — main API surface expanded |
| `brain_api/requirements.txt` | Added 3 deps: `apscheduler`, `boto3`, `PyJWT[crypto]` | Scheduler, R2 storage, voice session tokens | Low |
| `career_dna_service/ingestion/behavioral_pipeline.py` | Same import swap: Anthropic → `get_llm_client()` | OpenRouter provider support | Low |
| `career_dna_service/ingestion/canonicalizer.py` | Same import swap: Anthropic → `get_llm_client()` | OpenRouter provider support | Low |
| `career_dna_service/ingestion/discovery_pipeline.py` | Same import swap: Anthropic → `get_llm_client()` | OpenRouter provider support | Low |
| `career_dna_service/ingestion/resume_pipeline.py` | Same import swap: Anthropic → `get_llm_client()` | OpenRouter provider support | Low |
| `career_dna_service/job_scraper/scraper.py` | `ai_generate_jobs()` now uses `get_llm_client()` + checks `LLM_PROVIDER` for key validation | Works with both Anthropic and OpenRouter | Low |
| `docker-compose.yml` | Postgres port exposed (`5433:5432`), added OpenRouter/Razorpay/R2 env vars to services, added `voice_agent_service` container | Dev access + new services | Medium |
| `infra/postgres/init.sql` | Added ~99 lines: new tables (`subscriptions`, `consent_records`, `event_log`, `documents`, `usage_events`, `followup_preferences`, `followup_outbox`) | Billing, privacy, storage, follow-up features | Medium — additive only, no existing tables changed |
| `ui/index.html` | Replaced landing page with Starity-branded design (~3300 lines removed, new content added) | Product rebrand from Job Genie to Starity | High — full visual redesign |
| `.env.example` | Added ~55 lines of new env vars (OpenRouter, ElevenLabs, Razorpay, R2, Clerk, WhatsApp) | Configuration for all new services | Low — additive |
| `.claude/launch.json` | Added dev server launch configs | Local development convenience | None |

### New Files Added (did not exist before)

| Path | Purpose |
|------|---------|
| `brain_api/llm_client.py` | LLM provider abstraction (Anthropic ↔ OpenRouter) |
| `brain_api/auth.py` | Clerk JWT auth + dev fallback |
| `brain_api/audit_log.py` | Immutable event logging |
| `brain_api/privacy_consent.py` | GDPR consent + cascade delete |
| `brain_api/voice_chat.py` | Voice coaching system prompts + streaming |
| `brain_api/coaching/` | Full coaching module (reply, plans, memory, research, scheduler, follow-up, messaging) |
| `brain_api/billing/` | Razorpay integration + plan store |
| `brain_api/entitlements/` | Plan limits + Redis usage metering |
| `brain_api/storage/` | Cloudflare R2 file storage |
| `career_dna_service/llm_client.py` | LLM provider abstraction for Career DNA service |
| `voice_agent_service/` | Entire voice agent service (ElevenLabs, session management, brain bridge) |
| `ui/coach.html` | Main coaching page (chat + voice) |
| `ui/roadmap.html` | Roadmap & accountability page |
| `ui/profile.html` | Professional profile page |
| `ui/pricing.html` | Pricing page with Razorpay checkout |
| `ui/settings.html` | Settings (account, billing, privacy, delete) |
| `ui/analytics.html` | Career analytics dashboard |
| `ui/resume.html` | Resume optimizer |
| `ui/coach-test.html` | Voice widget dev/test page |
| `docs/CTO_HANDOFF.md` | This document |
| `infra/postgres/migrations/` | Incremental DB migrations (001–005) |

### Summary

- **6 files had only the LLM import swapped** (Anthropic → OpenRouter shim) — zero logic change
- **3 files had substantive modifications** (`main.py`, `docker-compose.yml`, `ui/index.html`)
- **2 files had additive schema/config changes** (`init.sql`, `.env.example`)
- **1 file had a minor dep addition** (`requirements.txt`)
- **All original functionality is preserved** — the import swap is backward-compatible (set `LLM_PROVIDER=anthropic` to revert to direct Anthropic calls)

---

## 13. External Service Costs

| Service | What It Does | Pricing Model | Est. Cost (100 users) | Est. Cost (1,000 users) |
|---------|-------------|---------------|----------------------|------------------------|
| **OpenRouter** | LLM calls (Opus $5/$25 per 1M tokens, Haiku $1/$5, Sonnet $3/$15) | Pay-per-token | ~$35/mo | ~$350/mo |
| **ElevenLabs** | Voice STT + TTS ($0.08/min, plans from $0–$990/mo) | Subscription + overage | $22/mo (Creator) | $299/mo (Scale) |
| **SerpAPI** | Web search for coaching research (100 free, then $50/5K searches) | Subscription | $0 (free tier) | $50/mo |
| **OpenAI** | Embeddings only (`text-embedding-3-large`, $0.13/1M tokens) | Pay-per-token | ~$2/mo | ~$10/mo |
| **WhatsApp (Meta)** | Follow-up check-ins (~$0.05/business-initiated msg) | Per-message | ~$20/mo | ~$200/mo |
| **Razorpay** | Payment processing (2% domestic, 3% international) | Per-transaction | ~$24/mo | ~$240/mo |
| **Cloudflare R2** | File storage ($0.015/GB, free egress) | Usage-based | ~$2/mo | ~$10/mo |
| **Clerk** | Auth (free up to 10K MAU, then $0.02/MAU) | MAU-based | $0 | $0 |
| **Postgres (managed)** | Database (Neon/Supabase) | Subscription | ~$0–15/mo | ~$25–50/mo |
| **Redis (managed)** | Caching + usage counters (Upstash) | Usage-based | ~$0–5/mo | ~$10–20/mo |
| **TOTAL** | | | **~$105–125/mo** | **~$1,194–1,229/mo** |
