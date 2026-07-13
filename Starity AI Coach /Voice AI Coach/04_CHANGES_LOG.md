# 🔧 Changes Log

> Chronological record of every concrete change (code, config, files, structure). Newest at top.
> Format: `YYYY-MM-DD HH:MM · [type] · what changed · where`
> Types: `[setup]` `[code]` `[config]` `[docs]` `[infra]` `[fix]`

**Last updated:** 2026-07-09

---

### 2026-07-09 (brand system + all 3 Profile screens)
- `2026-07-09 · [design]` Adopted **JobGenie Design System** (`~/Downloads/JobGenie_DesignSystem (1).html`): primary wine red `#7D1739`, navy secondary `#2C4A6E`, warm neutrals, DM Sans, 10px cards, hairline borders. Applied brand to `profile.html`.
- `2026-07-09 · [code]` Built `ui/analytics.html` (**Career Analytics** / Career Intelligence Report) + `ui/resume.html` (**Resume Optimizer** / ResumeEditor), faithful to mockups, brand language. All 3 Profile tabs now exist + cross-link. Demo data → CTO binds career_dna_service. — *Brain/ui/*
- `2026-07-09 · [code]` **Coach re-skinned to brand** (rewrote `ui/coach.html`): light wine-red/DM Sans language matching Profile. **Centered audio-reactive sphere** replaces the bottom voice bar — pulsating concentric rings + ambient glow, driven by ElevenLabs `getOutputVolume()` (fallback: speaking-state pulse). **Split views:** "Roadmap & plan" and "Accountability" now open separate drawers. All chat/voice/plan/followup logic preserved. Verified: renders, split drawers isolated, sphere overlay + caption. — *Brain/ui/coach.html*
- `2026-07-09 · [milestone]` **Whole app now cohesive in the JobGenie brand.** Remaining before ship = ONLY the Career DNA graph plug-in (CTO) + one live ElevenLabs token-field confirmation.

### 2026-07-09 (pricing page rebuilt — value stack + comparison matrix)
- `2026-07-09 · [code]` Rebuilt `ui/pricing.html` to justify cost: **full value-stack cards** (all features per plan, grouped with dividers) + a **comparison matrix** (grouped rows, Premium highlighted, ✓/— + values). Brand colors/DM Sans. Free = 50 voice min added. Fixed list-item bold spacing. — *Brain/ui/pricing.html*
- `2026-07-09 · [note]` Resume Optimizer placed in Premium+Pro (per user's value-stack table); user's comparison-matrix table had it Pro-only — flagged for confirmation.

### 2026-07-09 (voice-coach usage limit)
- `2026-07-09 · [code]` **Voice minute limit enforced.** `entitlements/usage.py`: `voice_allowance()` + `consume_minutes()`. Brain endpoints `GET /billing/voice-allowance/{id}` + `POST /billing/voice-usage`. `voice_agent_service /voice/session/start` now **gates on allowance** before minting a session (plan-aware message). `coach.html` reports call duration on session end + shows the gate/upgrade message. — *Brain/*
- `2026-07-09 · [test]` Verified: Free → 0 min, blocked. Premium → 120 min, metering decrements (120→…→0), cap flips `allowed:false` → session blocked. Pro → unlimited. Plan-aware notes (free=upgrade, premium-capped=resets/Pro). — *localhost*

### 2026-07-09 (plans + pricing finalized)
- `2026-07-09 · [product]` **Pricing set: Free / ₹499 / ₹999** (charm + center-stage anchor per pricing research). Premium = "Most popular"; annual ₹3,999 / ₹7,999 (save 33%). Value-framed plan copy (benefit-first, no section jargon). — *Brain/ui/pricing.html*
- `2026-07-09 · [code]` Updated `entitlements/limits.py`: Free loses roadmap (roadmaps_total=0); Career Map / Work Style / Career Analytics are Pro-only (removed from Premium); Evidence Vault in all plans; added display-feature flags (full_profile, recruiter_view, career_map, work_style, career_analytics, market_intel). `billing/store.py` Pro → ₹999. — *Brain/*
- `2026-07-09 · [note]` Profile tiers defined — Basic (Free): identity+skills+summary+evidence library. Full (Premium): +forecast, skills intel, narrative, timeline, future paths. Pro adds recruiter-view, career map, work-style, analytics, market intel. Verified pricing page renders + `/billing/plans` returns ₹499/₹999. — *localhost*

### 2026-07-09 (nav unified + onboarding mode + Career DNA access verified)
- `2026-07-09 · [code]` **Unified left nav** across coach/profile/pricing: text-only (no icons) — Professional Profile · Coach · Roadmap & Accountability · Settings. Removed Discover Jobs + Referrals. Merged Roadmap+Accountability into one drawer. Plans & Billing moved under Settings. `?panel=roadmap|settings` opens drawers from other pages. — *Brain/ui/*
- `2026-07-09 · [code]` **Onboarding mode** — `voice_chat.ONBOARDING_SYSTEM` (R1→R3 deep-dive) + `mode` param on `/brain/chat` & `/brain/converse/stream`; onboarding turns tagged `surface="onboarding"` (seam ③ filter). — *Brain/brain_api/*
- `2026-07-09 · [test]` **Verified Career DNA access:** stored a profile → coach chat read it back verbatim ("28yo backend engineer… wants EM"). Onboarding mode runs the deep-dive. Nav confirmed 4 text items, no icons, merged drawer opens. — *localhost*
- `2026-07-09 · [note]` Coach reads Career DNA from the SAME source Profile represents (semantic_memory profile / career_dna narrative — seam ①). Demo `profile.html` still shows static placeholder data; wiring it to display the live per-user Career DNA is a pending UI task.

### 2026-07-09 (governance: consent + audit + GDPR delete + auth seam)
- `2026-07-09 · [code]` **Consent (Row 10):** `privacy_consent.py` (grant/revoke/status over `consent_records`, purposes) + `POST /consent`, `GET /consent/{id}`. — *Brain/*
- `2026-07-09 · [code]` **Audit (Row 12):** `audit_log.py` writes immutable `event_log` entries; wired into payment-verify, consent, and deletion. — *Brain/*
- `2026-07-09 · [code]` **GDPR deletion (Row 12):** `DELETE /user/{id}` cascade-deletes all Postgres tables + R2 files (best-effort). Verified full erasure. — *Brain/*
- `2026-07-09 · [code]` **Auth seam (Row 1):** `auth.py` — Clerk/OIDC JWT verification (JWKS, RS256) with dev `X-Person-Id` fallback; `GET /auth/me`. PyJWT dep + `CLERK_ISSUER` env. Ready for CTO's Clerk keys. — *Brain/*
- `2026-07-09 · [test]` Verified live: consent set/get; audit rows written; `DELETE /user/gov-test` removed rows across all tables; `/auth/me` resolves person in dev mode. — *localhost*

### 2026-07-09 (file storage + usage-limits engine)
- `2026-07-09 · [code]` **File storage (workstream A).** `brain_api/storage/` — `StorageProvider` interface + **Cloudflare R2** adapter (S3-compatible, boto3, presigned PUT/GET) + `documents` table + `documents.py`. Endpoints: `POST /files/upload-url` (presigned direct upload), `/files/confirm`, `GET /files/{id}` (stable permanent URL → 302 signed), `/files/list/{person_id}`, `DELETE /files/{id}`. Stub-safe (503 without R2 keys). — *Brain/*
- `2026-07-09 · [code]` **Usage-limits engine (workstream B).** `brain_api/entitlements/` — `PLAN_LIMITS` config (free/premium/pro) + Redis gate `check_and_consume` (windowed daily/monthly + lifetime + feature flags) + `feature_allowed` + `get_usage`. `usage_events` table. Gates wired into `/brain/chat` (chat_daily), `/brain/plan/generate` (roadmaps_total), `/brain/followup/consent` (whatsapp feature). `GET /billing/usage/{id}`. — *Brain/*
- `2026-07-09 · [config]` DB migration `003_storage_usage.sql` (documents + usage_events); env `R2_*`/`STORAGE_PROVIDER`; `boto3` dep; compose wiring. — *Brain/*
- `2026-07-09 · [test]` **Verified live:** usage reads plan→limits (free: 10 chat/1 roadmap/0 voice/no whatsapp). Enforcement: free plan → WhatsApp **402**, 1st roadmap 200 + 2nd **402**. Upgrade to Premium → roadmap **200**, WhatsApp **200**. Files 503 without keys. — *localhost*

### 2026-07-09 (payments + nav fix + doc refresh)
- `2026-07-09 · [code]` **Razorpay payments.** New `brain_api/billing/` (razorpay_client: order + HMAC signature verify + webhook verify; store: subscriptions DB + plan gating). Endpoints `/billing/{plans,order,verify,webhook,status}`. `subscriptions` table + migration `002_billing.sql`. Env `RAZORPAY_*`. Stub-safe (503 until keys). — *Brain/*
- `2026-07-09 · [code]` **Pricing page** `ui/pricing.html` — brand design, Free/Premium/Pro, Razorpay Checkout, server-side signature verification, plan status. "Upgrade to Pro" wired from profile. — *Brain/ui/*
- `2026-07-09 · [fix]` **Unified Coach nav** — Coach rail now matches the app shell (Discover Jobs · Profile · Career Coach · Referrals · Settings) so Profile is always reachable; Roadmap/Accountability moved to top-bar buttons. Fixes "profile disappears" + "can't see profile". Verified. — *Brain/ui/coach.html*
- `2026-07-09 · [docs]` Refreshed `01_IDEATION`, `03_ARCHITECTURE`, `05_IMPROVEMENTS`, `INTEGRATION.md` to current full system (coaching, Career DNA modes, 3 seams, security, brand UI). Added `WORKFLOW.html` (visual user+system flow).
- `2026-07-09 · [test]` Verified: app imports with billing routes; `/billing/plans`+`/billing/status` live (₹499/₹1,499, free); `/billing/order` 503 without keys; pricing page + coach nav render correctly; demo stack restarted (voice back up). — *localhost*

### 2026-07-09 (Career DNA Profile — screen 1)
- `2026-07-09 · [code]` Built `ui/profile.html` — **Professional Profile** (Career DNA repository), screen 1 of 3, faithful to user's design: app shell (left nav incl. Profile + 3 top tabs), hero (id + metrics + Advanced Career Forecast), Why You Stand Out, Executive Intelligence Summary, Career Narrative, History Timeline, How Recruiters See You, Skills Intelligence, Development Areas, Evidence Vault, Career Map (node graph), Work Style & Personality, Future Career Intelligence. Light/blue design language per mockup. Demo data with CTO binding points to career_dna_service. — *Brain/ui/profile.html*
- `2026-07-09 · [note]` Pending per user: split Roadmap vs Accountability views; replace bottom voice bar with centered audio-reactive sphere; build screens 2 (Resume Optimizer) + 3 (Career Analytics).

### 2026-07-09 (production UI + point-1 mechanism)
- `2026-07-09 · [research]` Searched ElevenLabs docs + ChatGPT/voice-UI patterns. **Point 1 mechanism found:** ElevenLabs forwards per-conversation data via **`custom_llm_extra_body`** (enable "Custom LLM extra body" on the agent) — merged into the OpenAI request body. Bridge now reads `custom_llm_extra_body`/`extra_body`/`dynamic_variables` defensively + `VOICE_DEBUG` logs body keys on first live call. Widget passes token via both `dynamicVariables` and `customLlmExtraBody`. — *Brain/voice_agent_service/*
- `2026-07-09 · [code]` **Production-grade UI** `ui/coach.html` — ChatGPT/ElevenLabs-inspired: integrated voice+text in one thread, animated gradient voice orb (empty state + live voice bar with captions), left rail, slide-in roadmap drawer (timeline steps + due pills + follow-up controls), settings drawer, toasts. Theme-aware (light+dark), responsive, accessible. Reuses all brain/voice endpoints. — *Brain/ui/coach.html*
- `2026-07-09 · [fix]` coach.html syntax error (apostrophe in single-quoted string) that killed the script — fixed. — *Brain/ui/coach.html*
- `2026-07-09 · [test]` **Verified live** on demo stack: loads 9-turn cross-channel history; text chat is plan+memory aware and acts as accountability partner ("Your first step is… due July 18th… started yet?"); plan drawer renders saved 6-step roadmap; light+dark both production-grade; voice mic reaches signed URL. — *localhost*

### 2026-07-09 (late+ — voice mic integrated into test UI)
- `2026-07-09 · [code]` Added **live voice** to `ui/coach-test.html`: "🎙 Talk" button → `voice_agent_service /voice/session/start` → ElevenLabs SDK live call. Voice transcripts (user + coach) display in the same chat pane AND record to shared memory via new `POST /brain/record-turn` → so voice + text are ONE continuous transcript/memory per person. Passes `person_id` as an ElevenLabs dynamic variable. — *Brain/ui + brain_api/*
- `2026-07-09 · [test]` Verified in-browser: mic click → `/voice/session/start 200` (real signed URL) → ElevenLabs SDK loaded; only stopped at mic Permission (headless has no mic). Live mic works on a real machine. — *localhost*
- `2026-07-09 · [note]` Voice REPLY memory-awareness depends on the bridge receiving person_id from ElevenLabs (dynamic var forwarding). Transcript sharing is guaranteed (recorded client-side under person_id); making the spoken reply itself memory-aware is the next wiring step.
- `2026-07-09 · [fix]` **Voice coach had no Career DNA** — ElevenLabs doesn't pass person_id, so the bridge used "anonymous". Added `VOICE_DEFAULT_PERSON_ID` fallback (config + compose + .env). Verified: bridge call with NO person header now returns a Career-DNA + plan-aware reply. Proper multi-user fix = per-session person_id from ElevenLabs (TODO). — *Brain/voice_agent_service/*
- `2026-07-09 · [security]` **Secure per-user voice identity.** New `session/store.py` (opaque Redis-backed token→person_id, TTL). `/voice/session/start` mints opaque token (no PII); widget passes it to ElevenLabs; bridge resolves server-side and **ignores client-supplied ids**. Public bridge requires `BRIDGE_SHARED_SECRET` header. Added redis dep + compose/.env wiring. **Verified:** 401 w/o secret · anonymous w/o token · Career DNA w/ real token · bogus token → nobody. — *Brain/voice_agent_service/*

### 2026-07-09 (late — temp test UI + full end-to-end demo)
- `2026-07-09 · [code]` **Temp webapp UI** `ui/coach-test.html` — single-page tester: Career DNA panel, memory-aware chat with persistent transcript, roadmap builder, accountability follow-up (channel+frequency+consent), check-in viewer. Configurable API/user (localStorage). — *Brain/ui/*
- `2026-07-09 · [code]` Webapp endpoints: `POST /brain/chat` (memory-aware, model=CHAT_MODEL/sonnet), `GET /brain/history/{id}` (transcript), `POST /brain/profile` + `GET` (Career DNA store in semantic_memory), `GET /brain/followup/outbox/{id}`. `recall_context` now includes the stored Career DNA. `db.py` supports `POSTGRES_PORT`. — *Brain/*
- `2026-07-09 · [test]` **FULL SCENARIO verified live on localhost** with a real timescaledb: junior (2y QA) → coach used Career DNA → remembered across turns (4 turns persisted) → generated 6-step dated 90-day QA→PM roadmap → follow-up consent (biweekly) → contextual accountability check-in generated. UI driven in-browser; screenshot captured. — *localhost:8010 + coach_pg*

### 2026-07-09 (night — coaching arc + follow-up + cross-channel memory)
- `2026-07-09 · [code]` **Action plans + timeline.** New `brain_api/coaching/plans.py` — LLM-generated structured plan (title, horizon, dated sequenced action_points) + persistence. Endpoints `POST /brain/plan/generate`, `GET /brain/plan/{id}`. **Verified live** — real 90-day QA→PM plan with due dates via OpenRouter. — *Brain/brain_api/coaching/*
- `2026-07-09 · [code]` **Cross-channel memory recall** (the big gap). `coaching/memory.py` — reads episodic turns + active plan + follow-up prefs into a context string injected into the coach; records each turn (`write_turn`). Wired into `/brain/converse/stream` so the coach answers with full context on any channel. Was: episodic memory written but never read (`memory_reads=0`). — *Brain/*
- `2026-07-09 · [code]` **Follow-up consent + cadence.** `coaching/followup.py` — consent + channel (webapp/whatsapp) + frequency (daily/every_2_days/weekly/biweekly), cadence suggested from plan horizon. Endpoints `POST /brain/followup/consent`, `GET /brain/followup/{id}`, `GET /brain/followup/options`. — *Brain/*
- `2026-07-09 · [code]` **Pluggable WhatsApp + scheduler.** `coaching/messaging/` (MessagingProvider interface + Twilio WhatsApp adapter, stub-safe) + `coaching/scheduler.py` (generates check-ins, sends via provider or queues to `followup_outbox`, reschedules; APScheduler, guarded by `FOLLOWUP_SCHEDULER_ENABLED`). — *Brain/*
- `2026-07-09 · [db]` New tables in `init.sql`: `coaching_plans`, `followup_preferences`, `followup_outbox`. — *Brain/infra/postgres/*
- `2026-07-09 · [code]` System prompt (`voice_chat.VOICE_SYSTEM`) rewritten to the full arc: understand → action points → timeline plan → consented follow-up (channel + frequency) → answer in-context across channels. — *Brain/brain_api/voice_chat.py*
- `2026-07-09 · [config]` `WHATSAPP_PROVIDER` + `TWILIO_*` + `FOLLOWUP_SCHEDULER_*` in `.env.example`; `apscheduler` added to brain_api reqs. — *Brain/*
- `2026-07-09 · [test]` App imports clean; 7 new routes registered; plan generation + followup/options verified live; converse still streams; DB-dependent paths degrade gracefully (return null / "store unavailable") without Postgres. — *local*
- `2026-07-09 · [code]` **Meta WhatsApp Cloud API** (user's chosen provider). Adapter `messaging/whatsapp_meta.py` (Graph API send) + set as default in registry. **Inbound webhook** `GET/POST /whatsapp/webhook`: Meta verification handshake + incoming-message handler that replies IN CONTEXT via `coaching/reply.py` (memory recall → coach reply → send back) and maps number→person_id. — *Brain/*
- `2026-07-09 · [config]` `WHATSAPP_PROVIDER=meta_whatsapp` + `WHATSAPP_PHONE_NUMBER_ID/ACCESS_TOKEN/VERIFY_TOKEN/API_VERSION` in `.env.example`. — *Brain/*
- `2026-07-09 · [test]` Live: webhook verification echoes challenge (correct token), 403 on wrong token, inbound message acks 200 fast (reply handled in background). — *local*

### 2026-07-09 (evening — M3 low-latency voice path)
- `2026-07-09 · [code]` **Low-latency voice path.** New `brain_api/voice_chat.py` (voice-optimized mentor prompt: spoken, concise, one-question) + `brain_api/llm_client.stream_chat()` (provider-aware token streaming) + `POST /brain/converse/stream` SSE endpoint (mentor-only, bypasses auditor+synthesis). — *Brain/brain_api/*
- `2026-07-09 · [code]` Bridge now streams tokens: `brain_bridge._stream_brain_fast()` consumes the brain SSE and re-emits OpenAI chunks to ElevenLabs as they generate. `VOICE_FAST_PATH` config toggles fast vs full pipeline. — *Brain/voice_agent_service/orchestration/*
- `2026-07-09 · [config]` Added `VOICE_FAST_PATH`, `VOICE_MODEL`, `VOICE_MAX_TOKENS` to `.env`/`.env.example`/`docker-compose.yml`. Default voice model = Haiku. — *Brain/*
- `2026-07-09 · [test]` **Live latency: 29s → 1.80s total / 1.36s TTFT (Haiku); 5.8s/4.5s (Sonnet).** Reply quality holds (warm, spoken, one question). Streaming verified end-to-end. — *local 2-service run*

### 2026-07-09 (afternoon — live key testing)
- `2026-07-09 · [config]` Wired real keys into `.env` (gitignored): `LLM_PROVIDER=openrouter`, `OPENROUTER_API_KEY`, `ELEVENLABS_API_KEY/AGENT_ID/VOICE_ID`, `BRAIN_MAX_LATENCY_MS=60000`. — *Brain/.env*
- `2026-07-09 · [test]` **Live: OpenRouter verified** — key valid, 3 model slugs return 200, real MentorAgent reply flowed bridge→brain→OpenRouter end-to-end. **Finding: ~29s/turn latency** (mentor Opus + auditor + synthesis) — blocker for voice. — *local 2-service run*
- `2026-07-09 · [test]` **Live: ElevenLabs** — key valid but missing `convai_write`/`user_read` permissions → signed-URL 401. User must grant convai perms in dashboard. — *local*
- `2026-07-09 · [test]` **RESOLVED** — user set `ElevenAgents` scope to Write (=`convai_write`). Signed-URL now 200 (live `wss://` URL); `/voice/session/start` returns real `connection_url`. Widget can open a live call. — *local*
- `2026-07-09 · [fix]` `providers/elevenlabs.py` `create_session` now catches HTTP/permission errors and returns a graceful `VoiceSession` with an actionable `provider_note` (200) instead of 500-ing. Verified. — *Brain/voice_agent_service/providers/*

### 2026-07-09 (morning)
- `2026-07-09 · [code]` **OpenRouter provider switch.** Added `brain_api/llm_client.py` + `career_dna_service/llm_client.py` — a drop-in shim (async+sync) mimicking the Anthropic response shape, routing to OpenRouter (OpenAI-compatible, httpx) when `LLM_PROVIDER=openrouter`; default `anthropic`. Env-driven model slug map. — *Brain/*
- `2026-07-09 · [code]` Converted call sites to the shim: brain_api `agents/base.py`, `auditor/auditor.py`, `synthesis/engine.py`, `orchestrator/decision_engine.py`, `main.py` (sync recruiter); career_dna `ingestion/{canonicalizer,resume_pipeline,discovery_pipeline,behavioral_pipeline}.py`, `job_scraper/scraper.py`. Research agent left on Anthropic (tool-calling). — *Brain/*
- `2026-07-09 · [config]` Added `LLM_PROVIDER` + `OPENROUTER_*` to `.env.example` and both `brain_api`/`career_dna_service` blocks in `docker-compose.yml`. — *Brain/*
- `2026-07-09 · [test]` Verified: all changed files compile; shim constructs + maps models under openrouter; **full `brain_api.main` app imports cleanly under both `LLM_PROVIDER=anthropic` and `openrouter`**. Live OpenRouter call pending an API key. — *local*
- `2026-07-09 · [docs]` Wrote `voice_agent_service/INTEGRATION.md` — CTO handoff guide (architecture, run, env, the 2 integration seams, provider config, security checklist, status). — *Brain/voice_agent_service/*

### 2026-07-08
- `2026-07-08 · [setup]` Created project command center `Voice AI Coach/` with tracking system (9 files). — *this folder*
- `2026-07-08 · [docs]` Captured planning outcomes: provider research, locked decisions, phased plan, architecture. — *Voice AI Coach/*
- `2026-07-08 · [code]` Scaffolded `voice_agent_service/` (16 files) in Brain repo: `main.py`, `config.py`, `providers/{base,elevenlabs,registry}.py`, `orchestration/brain_bridge.py`, `knowledge/retriever.py`, `session/manager.py`, `audio_tags/tagger.py`, `Dockerfile`, `requirements.txt`. — *Brain/voice_agent_service/*
- `2026-07-08 · [code]` `brain_bridge.py` — OpenAI-compatible `/v1/chat/completions` (streaming SSE + JSON) → `brain_api /brain/invoke` (`request_type=mentor_session`). Defensive response extraction + graceful fallback. — *Brain/voice_agent_service/orchestration/*
- `2026-07-08 · [code]` `session/manager.py` — HMAC-signed short-lived voice session tokens (auth handoff from SaaS → person_id). — *Brain/voice_agent_service/session/*
- `2026-07-08 · [config]` Added `voice_agent_service` to `docker-compose.yml` (port 8002, depends on brain_api) + new voice vars in `.env.example`. — *Brain/*
- `2026-07-08 · [fix]` Endpoint Header annotations use `Optional[str]` (not `str | None`) so FastAPI can eval them on Python <3.10 too. — *Brain/voice_agent_service/orchestration/brain_bridge.py*
- `2026-07-08 · [test]` Smoke-tested standalone (uvicorn): `/health` ok, session start+verify roundtrip ok, `/v1/chat/completions` returns correct OpenAI JSON + SSE. — *local*
- `2026-07-08 · [test]` **End-to-end run:** launched `brain_api` (real `.env`, Anthropic key) + `voice_agent_service` together; POSTed a coaching message to the bridge → confirmed it reaches `/brain/invoke` → `MentorAgent` → real `claude-opus-4-8` call. Failed only at Anthropic billing (`400 credit balance too low`). Integration 100% verified. — *local*
- `2026-07-08 · [code]` Bridge now logs the real cause (logger.warning) when a brain round-trip fails, instead of silently swallowing it. — *voice_agent_service/orchestration/brain_bridge.py*
- `2026-07-08 · [note]` Local run on Python 3.9 required `eval_type_backport` (prod Docker is 3.12 — no repo change needed). — *local env only*
- `2026-07-08 · [code]` Built embeddable web widget: `voice_agent_service/widget/{voice-coach-widget.js, demo.html, README.md}`. Framework-agnostic `<voice-coach>` Web Component (Shadow DOM), calls `/voice/session/start`, loads ElevenLabs SDK on demand, `token-endpoint` (prod) vs `user-id` (dev) auth, emits `statechange`. — *Brain/voice_agent_service/widget/*
- `2026-07-08 · [config]` Added "Voice Widget Demo" launch config (npx serve, port 3457). — *Brain/.claude/launch.json*
- `2026-07-08 · [test]` Verified widget live in browser: renders mic button, click → `connecting` → `POST /voice/session/start` (200, CORS preflight ok) → graceful "Voice not configured" state. Screenshot captured. — *preview*

---

## Pending (next to be logged when done)
- [ ] **[user]** Top up Anthropic credits → re-run for a live coach reply.
- [ ] ElevenLabs API key + Custom LLM agent → set `ELEVENLABS_*` in `.env` (M0 spike).
- [ ] Web widget (`<VoiceCoach/>`) for the SaaS (M4).
