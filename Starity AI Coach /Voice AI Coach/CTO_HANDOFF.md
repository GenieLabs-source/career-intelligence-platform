# Genie Career Coach — CTO Handoff

**Audience:** the engineer connecting this product to the primary Job Genie / Career Intelligence platform.
**Last updated:** 2026-07-09
**Companion docs:** `voice_agent_service/INTEGRATION.md` (repo), `WORKFLOW.html` (visual flow), `03_ARCHITECTURE.md`, `08_DECISIONS.md`.

---

## 0. TL;DR (read this first)

We built the **conversational coaching product** that sits *on top of* your Career DNA graph:
a human-grade **voice + chat career coach** that gives users a **plan → dated roadmap → accountability**,
plus the **billing, usage-limits, file-storage, and governance** plumbing a real SaaS needs.

Your job is to connect it at **three HTTP seams** (§4) and provide **auth + the Career DNA graph**.
Everything else — coach brain, memory, plans, follow-ups, payments, usage limits, storage, consent,
GDPR deletion, the UI — is **built and verified**.

> **One-liner:** *The agent is the ears/mouth/turn-taking + memory layer. Your Brain is the reasoning backend (seam ②), your graph is the data (seam ①), and your ingestion is where onboarding transcripts become Career DNA (seam ③). Point the three endpoints at your services and it's connected.*

---

## 1. Where we started → what we achieved → where it is now

**Started (day 1):** the repo already had a multi-agent "brain" (`brain_api`, incl. a `MentorAgent`) and a
Career DNA service (`career_dna_service`, Neo4j). There was **no voice**, **no coaching engine**
(plans/accountability), **no billing**, **no storage**, **no usage limits**, **no governance**, **no product UI**.

**Achieved:**
- **Voice + chat coach** — ElevenLabs voice (~1.8 s latency) + text, sharing one cross-channel memory.
- **Coaching engine** — LLM-drafted **dated roadmaps**, **accountability** follow-ups (WhatsApp/webapp) with consent + cadence, a scheduler.
- **Payments** — Razorpay (order → signature verify → webhook → subscription).
- **Usage limits** — per-plan entitlements enforced in Redis.
- **File storage** — Cloudflare R2 (S3-compatible) with presigned URLs + stable permanent file links.
- **Governance** — consent management, immutable audit log, one-call **GDPR account deletion**.
- **Security** — opaque Redis voice-session tokens (no PII in transit), shared-secret on the public bridge, Clerk-ready JWT auth seam.
- **Product UI** — brand-styled (wine-red `#7D1739`, DM Sans): Coach, Professional Profile (Career DNA), Pricing/Billing.

**Where it is now:** all of the above is **built and verified on a local stack** (Postgres + Redis + the three
Python services). What remains is **your** integration: connect the Career DNA graph, turn on Clerk auth, and
drop in the external API keys (Razorpay, R2, ElevenLabs, OpenRouter). See §9 (what's done vs pending).

---

## 2. The two products and how they meet

```
        ┌──────────────────────────── YOUR primary platform ───────────────────────────┐
        │  Auth (Clerk)      Career DNA graph (Neo4j)      Advanced Career Intelligence  │
        │      │                    ▲   │                          ▲                     │
        └──────┼────────────────────┼───┼──────────────────────────┼─────────────────────┘
     person_id │            seam ①  │   │ seam ③              seam ②│
        ┌──────▼────────────────────┼───▼──────────────────────────┼─────────────────────┐
        │                    THIS product (what we built)                                 │
        │  voice_agent_service  ──►  brain_api (coach brain)  ──►  Postgres · Redis · R2   │
        │  (ElevenLabs I/O,          (LLM reasoning, plans,                                │
        │   bridge, sessions)         memory, billing, usage)                             │
        │            ▲                                                                     │
        │      ui/ (Coach · Profile · Pricing)                                            │
        └─────────────────────────────────────────────────────────────────────────────────┘
```

- **`voice_agent_service`** = surface/IO (STT/TTS/turn-taking via ElevenLabs, the OpenAI-compatible bridge, session security).
- **`brain_api`** = the coach's reasoning + all product logic (but it **doesn't think on its own** — every reply/plan/check-in is authored by an **LLM**; `brain_api` orchestrates).
- **`career_dna_service`** = the Career DNA graph — **your advanced layer** lives here.

---

## 3. The agent has TWO modes (important)

| Mode | What it does | Built? | Where |
|------|--------------|--------|-------|
| **Coaching (consumer)** | Reads Career DNA → advises, drafts dated roadmap, holds accountable | ✅ Built & verified | `brain_api/voice_chat.py`, `brain_api/coaching/` |
| **Onboarding (producer)** | R1→R3 deep-dive interview whose transcript **builds** the Career DNA | ⏳ Prompt + transcript-forwarding remaining (I can build) | see §4 seam ③ |

The onboarding deep-dive is what your **User Journey mindmap** calls "Coach jumps in → every question earns a graph write."

---

## 4. The THREE integration seams (your connection points)

| Seam | What flows | Endpoint / mechanism | Points at today | Point it at |
|------|-----------|----------------------|-----------------|-------------|
| **① Career DNA read** | Grounding for every coach turn | `GET /career-dna/narrative/{person_id}` | `career_dna_service` (`CAREER_DNA_SERVICE_URL`) | **Your Career DNA graph** |
| **② Reasoning (Brain)** | Coach replies, roadmaps | `/brain/converse/stream`, `/brain/chat`, `/brain/plan/generate` | `brain_api` (`BRAIN_API_URL`) | **Your advanced Brain** — implement these 3, or wrap ours |
| **③ Career DNA write (onboarding)** | Every transcript turn → graph | `coaching/memory.py::write_turn` (already emits every turn) | Postgres `episodic_memory` | **Your ingestion** (`career_dna_service/ingestion/*`) |

**Seam ① — read** — the grounding fetch lives in `voice_agent_service/knowledge/retriever.py` (`get_career_dna_summary`) and `brain_api/coaching/memory.py` (`recall_context`). Change `CAREER_DNA_SERVICE_URL` to your service; keep the `/career-dna/narrative/{person_id}` contract (returns `{narrative: "..."}`).

**Seam ② — reasoning** — the bridge (`voice_agent_service/orchestration/brain_bridge.py`) calls `BRAIN_API_URL`. Your advanced Brain either implements `/brain/converse/stream` (SSE), `/brain/chat` (JSON), `/brain/plan/generate` (JSON), or wraps our `brain_api`. Contracts are in `brain_api/main.py`.

**Seam ③ — write (onboarding)** — two options:
1. **Tap the stream:** consume `episodic_memory` (Postgres) rows written by `write_turn`.
2. **Push:** have the agent POST each finalized turn to your `/ingest/conversation`. Your pipelines (`discovery_pipeline.py`, `canonicalizer.py`, `behavioral_pipeline.py`) turn each answer into a validated graph node (confidence + evidence).

**To enable onboarding mode:** give the agent the deep-dive prompt (a variant of `brain_api/voice_chat.py::VOICE_SYSTEM`) selectable per session, and wire seam ③. *I can build this mode on request.*

---

## 5. Repository / directory guide — what lives in each file

> Paths are relative to the repo root (`/Users/apple/Desktop/Extension/Brain`).

### `voice_agent_service/` — surface / IO layer (port 8002)
| File | What it does |
|------|--------------|
| `main.py` | FastAPI app: `/health`, `POST /voice/session/start` (mint session), `/voice/session/verify` |
| `config.py` | All config/env (provider, brain URL, secrets, fast-path, default person) |
| `orchestration/brain_bridge.py` | **The bridge** — OpenAI-compatible `POST /v1/chat/completions` that ElevenLabs calls; resolves identity from the opaque token; streams the brain's reply |
| `providers/base.py` | `VoiceProvider` interface (STT/TTS/session) |
| `providers/elevenlabs.py` | ElevenLabs adapter (signed URL, TTS, knowledge base) |
| `providers/registry.py` | Picks the provider from env (swap ElevenLabs→Cartesia here) |
| `session/store.py` | **Opaque Redis session tokens** (token→person_id, TTL) — the security core |
| `session/manager.py` | HMAC token helpers (legacy handoff) |
| `knowledge/retriever.py` | **Seam ①** — fetches Career DNA narrative for grounding |
| `audio_tags/tagger.py` | Injects expressive audio tags for scripted TTS |
| `widget/voice-coach-widget.js` | Embeddable `<voice-coach>` Web Component (drop into any page) |
| `widget/demo.html`, `widget/README.md` | Widget demo + embed instructions |
| `INTEGRATION.md` | Integration guide (this doc's companion) |

### `brain_api/` — coach brain + all product logic (port 8000)
| File | What it does |
|------|--------------|
| `main.py` | **All HTTP endpoints** — orchestrator invoke, coaching (`/brain/*`), billing (`/billing/*`), files (`/files/*`), consent (`/consent`), auth (`/auth/me`), GDPR (`DELETE /user/{id}`), recruiter |
| `llm_client.py` | **LLM provider shim** — Anthropic **or** OpenRouter via `LLM_PROVIDER`; `stream_chat()` for streaming |
| `voice_chat.py` | **Voice-optimized coach prompt** + streaming reply (`VOICE_SYSTEM`, `stream_voice_reply`) — the coaching-mode personality |
| `auth.py` | **Seam for auth (Row 1)** — Clerk/OIDC JWT verification (JWKS/RS256) + dev `X-Person-Id` fallback |
| `audit_log.py` | Immutable audit writer → `event_log` |
| `privacy_consent.py` | Consent grant/revoke/status + **GDPR cascade delete** across all tables |
| **`agents/`** | The multi-agent brain (pre-existing): `mentor.py` (coach), `base.py` (LLM base), `execution.py`, `research.py` (tools), `planner.py`, `critic.py`, etc. |
| **`orchestrator/`** | `decision_engine.py` (intent→agents), `agent_coordinator.py`, `confidence_controller.py` |
| `auditor/auditor.py` | Hallucination/confidence/bias auditor (for the high-stakes text path) |
| `synthesis/engine.py` | Response synthesis + explainability |
| `models/` | Pydantic/dataclass models (`orchestrator.py`, `agent.py`, `audit.py`) |
| **`coaching/`** | **The coaching engine (built):** |
| `coaching/db.py` | Postgres connection helper (used by all coaching modules) |
| `coaching/memory.py` | **Cross-channel memory** — `recall_context` (read), `write_turn` (**seam ③ tap**), Career DNA profile store, history |
| `coaching/plans.py` | **Roadmap generator** — LLM drafts structured dated plan; save/get (`coaching_plans`) |
| `coaching/followup.py` | Consent + cadence (frequency ↔ plan horizon) |
| `coaching/scheduler.py` | Generates + delivers accountability check-ins (APScheduler) |
| `coaching/reply.py` | Memory-aware coach reply for text channels (chat/WhatsApp) |
| `coaching/messaging/base.py` | `MessagingProvider` interface |
| `coaching/messaging/whatsapp_meta.py` | **Meta WhatsApp Cloud API** adapter (default) |
| `coaching/messaging/whatsapp_twilio.py` | Twilio WhatsApp adapter (alt) |
| `coaching/messaging/registry.py` | Picks the WhatsApp provider |
| **`billing/`** | **Payments (built):** |
| `billing/razorpay_client.py` | Order creation + HMAC signature verify + webhook verify |
| `billing/store.py` | `PLANS` catalogue + `subscriptions` table (activate/status) |
| **`entitlements/`** | **Usage limits (built):** |
| `entitlements/limits.py` | `PLAN_LIMITS` config (free/premium/pro) — **edit plan limits here** |
| `entitlements/usage.py` | Redis quota gate `check_and_consume`, `feature_allowed`, `get_usage` |
| **`storage/`** | **File storage (built):** |
| `storage/base.py` | `StorageProvider` interface |
| `storage/r2.py` | Cloudflare R2 adapter (presigned PUT/GET) |
| `storage/registry.py` | Picks the storage provider (R2/S3/MinIO) |
| `storage/documents.py` | `documents` table (file pointers) + key generation |
| `cache/redis_cache.py` | Redis cache helper |
| `workspaces.py` | Multi-step "workspace" flows |

### `career_dna_service/` — Career DNA graph (port 8001) — **YOUR advanced layer**
| File | What it does |
|------|--------------|
| `main.py` | Career DNA API — incl. `GET /career-dna/narrative/{person_id}` (**seam ①**) |
| `graph/neo4j_client.py`, `graph/queries/*` | Neo4j client + graph queries (profile, trajectory, skill gap, referrals…) |
| **`ingestion/`** | **Seam ③ target:** `discovery_pipeline.py`, `canonicalizer.py`, `behavioral_pipeline.py`, `resume_pipeline.py`, `file_parser.py`, `outcome_pipeline.py`, `taxonomy.py` |
| `embeddings.py` | Vector embeddings for semantic search |
| `privacy/mediator.py` | Consent gate for behavioral data |
| `job_scraper/*` | Job discovery/scraping subsystem |

### `ui/` — front-end (brand: wine-red `#7D1739`, DM Sans)
| File | What it does |
|------|--------------|
| `coach.html` | **The Coach app** — integrated voice + text, roadmap drawer, accountability, animated orb |
| `profile.html` | **Professional Profile** (Career DNA repository) — screen 1 of 3 |
| `pricing.html` | **Plans & Billing** — Razorpay checkout + plan status |
| `coach-test.html` | Developer test harness |
| `index.html` | Original brain UI |
| *(planned)* `resume.html`, `analytics.html` | Resume Optimizer + Career Analytics screens (designs provided, not yet built) |

### `infra/` & root
| File | What it does |
|------|--------------|
| `infra/postgres/init.sql` | **Full DB schema** (all tables) |
| `infra/postgres/migrations/001_coaching.sql` | coaching_plans, followup_preferences, followup_outbox |
| `infra/postgres/migrations/002_billing.sql` | subscriptions |
| `infra/postgres/migrations/003_storage_usage.sql` | documents, usage_events |
| `docker-compose.yml` | All services (neo4j, postgres, redis, the 3 Python services, ui) |
| `.env.example` | Every env var, documented |

---

## 6. Data & storage map (where every piece lives)

Keyed on one `person_id` across all stores. Full annotated table in `DATA_MAP` section of chat / `03_ARCHITECTURE.md`.

| Data | Store | Code |
|------|-------|------|
| Identity | **Clerk** | `brain_api/auth.py` |
| Résumés · evidence · voice audio | **Cloudflare R2** | `brain_api/storage/` + `documents` table |
| Career DNA graph | **Neo4j** | `career_dna_service/` |
| Transcripts / facts / roadmaps / follow-ups / consent / subscriptions / usage-log / documents / audit | **Postgres** | `brain_api/coaching/`, `billing/`, `storage/`, `privacy_consent.py` |
| Live usage counters · voice session tokens | **Redis** | `brain_api/entitlements/usage.py`, `voice_agent_service/session/store.py` |
| Plan limits (rules) | **Code config** | `brain_api/entitlements/limits.py` |

---

## 7. Environment variables (what to set)

| Var | For | Notes |
|-----|-----|-------|
| `LLM_PROVIDER`, `OPENROUTER_API_KEY`, `OPENROUTER_MODEL_*` | Reasoning | `openrouter` in use; Anthropic default |
| `ANTHROPIC_API_KEY` | Reasoning | still needed for the tool-using research agent |
| `CAREER_DNA_SERVICE_URL` | **Seam ①** | point at your graph |
| `BRAIN_API_URL` | **Seam ②** | point at your Brain (or keep ours) |
| `ELEVENLABS_API_KEY`, `_AGENT_ID`, `_VOICE_ID` | Voice | ElevenLabs agent (Custom LLM → the bridge) |
| `BRIDGE_SHARED_SECRET`, `VOICE_DEBUG` | Voice security | set as a header on the ElevenLabs Custom LLM |
| `WHATSAPP_PROVIDER`, `WHATSAPP_PHONE_NUMBER_ID`, `_ACCESS_TOKEN`, `_VERIFY_TOKEN` | WhatsApp (Meta) | webhook → `/whatsapp/webhook` |
| `RAZORPAY_KEY_ID`, `_KEY_SECRET`, `_WEBHOOK_SECRET` | Payments | webhook → `/billing/webhook` |
| `STORAGE_PROVIDER`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` | Storage | Cloudflare R2 |
| `CLERK_ISSUER` (`CLERK_JWKS_URL`) | Auth | empty = dev mode (trust `X-Person-Id`) |
| `POSTGRES_*`, `REDIS_URL`, `NEO4J_*` | Data | standard |

All documented in `.env.example`.

---

## 8. How to run (local)

```bash
cp .env.example .env          # fill in keys
docker compose up --build
# apply migrations if the DB volume already existed:
docker compose exec -T postgres psql -U brain -d brain < infra/postgres/migrations/001_coaching.sql
docker compose exec -T postgres psql -U brain -d brain < infra/postgres/migrations/002_billing.sql
docker compose exec -T postgres psql -U brain -d brain < infra/postgres/migrations/003_storage_usage.sql
```
Services: brain_api `:8000` · career_dna_service `:8001` · voice_agent_service `:8002` · ui `:3000`.

---

## 9. Status — done vs pending, and who owns what

**✅ Built & verified (mine):** voice + chat coach, cross-channel memory, roadmaps, accountability + WhatsApp, payments (Razorpay), usage limits, file storage (R2), consent, audit, GDPR deletion, opaque-token security, brand UI (Coach/Profile/Pricing), the auth seam.

**⏳ Pending — mine (small):** onboarding "deep-dive" mode; Resume Optimizer + Career Analytics UI screens; front-end for uploads/usage/consent.

**⏳ Pending — yours (CTO):**
1. **Career DNA graph** (seam ①/③) — your advanced Career Intelligence layer + ingestion.
2. **Auth** — provision Clerk, set `CLERK_ISSUER`; the verification code is ready (`brain_api/auth.py`).
3. **External keys** — Razorpay, R2, ElevenLabs, OpenRouter into prod env.
4. **Decide onboarding transcript hand-off** (tap `episodic_memory` vs push to `/ingest/conversation`).

---

## 10. Deployment recommendation (no Vercel / no Supabase)

The system is a Dockerized, long-running, streaming architecture (not serverless-friendly).

| Piece | Recommended |
|-------|-------------|
| Python services (the 3 containers) | **Railway** or **Render** (run the Dockerfiles); or a single **Hetzner/DO VPS** + `docker compose` (cheapest, keeps TimescaleDB) |
| Postgres | Own **Timescale** container (keeps hypertables) or **Neon** (drop the 2 `create_hypertable` calls in `init.sql`) |
| Redis | Upstash / own container |
| Career DNA graph | **Neo4j Aura** |
| Auth | **Clerk** |
| Files | **Cloudflare R2** |
| Frontend | Cloudflare Pages / Netlify / same host |
| Voice | Region near users (India); the bridge is a public HTTPS endpoint (replaces the dev tunnel) |

---

## 11. Security & governance summary
- **Voice identity:** opaque, short-lived, Redis-stored session tokens; no PII to ElevenLabs; `BRIDGE_SHARED_SECRET` gates the public bridge; client-supplied ids never trusted. (`voice_agent_service/session/store.py`, `orchestration/brain_bridge.py`)
- **Auth:** Clerk JWT verification, dev fallback. (`brain_api/auth.py`)
- **Consent:** per-purpose grant/revoke. (`brain_api/privacy_consent.py`)
- **Audit:** immutable `event_log` on sensitive actions. (`brain_api/audit_log.py`)
- **GDPR:** `DELETE /user/{person_id}` cascades across Postgres + R2. (`brain_api/main.py`, `privacy_consent.py`)
- **Prod hardening TODO:** tighten CORS from `*` to your origin; keep `brain_api` internal (browser → your authenticated backend → brain_api); rotate secrets via a manager.

---

*Questions map to files — every capability above names the file it lives in. Start at `docker-compose.yml` for the service graph, `brain_api/main.py` for the endpoints, and the three seams in §4 for your integration.*
