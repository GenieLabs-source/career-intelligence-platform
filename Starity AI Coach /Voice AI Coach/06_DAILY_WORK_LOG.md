# 📅 Daily Work Log

> Twice-daily journal: **Midday (~13:00)** and **Day-end (~21:00)**. Newest day at top.
> Each entry: what was done · decisions · blockers · next action.
>
> **RULE:** No day ends without an entry here. Copy the template below for each new check-in.

---

## Template (copy me)
```
## YYYY-MM-DD

### 🌙 Day-end (~21:00)
- **Done today:**
- **Decisions:**
- **Changes logged:** (→ 04_CHANGES_LOG.md)
- **Improvements:** (→ 05_IMPROVEMENTS.md)
- **Milestone movement:** (→ 07_MILESTONES.md)
- **Blockers:**
- **First action tomorrow:**

### 🕐 Midday (~13:00)
- **Morning progress:**
- **Blockers:**
- **Afternoon focus:**
```

---

## 2026-07-09

### 🎨 Production UI + security + point-1 (~01:00)
- **Security:** voice now has the same per-user Career DNA access as chat, via opaque Redis session tokens (no PII in transit), shared-secret on the public bridge, no client-trusted ids. Verified: 401 w/o secret, anonymous w/o token, DNA w/ token, bogus token → nobody.
- **Point 1 solved:** ElevenLabs forwards per-call data via `custom_llm_extra_body`; bridge reads it (+ debug log for the one live confirmation). Widget passes the session token.
- **Production UI** `ui/coach.html`: integrated voice+text, animated orb, roadmap drawer, theme-aware, responsive. Verified live (history, memory-aware accountability chat, plan drawer, both themes). Fixed a syntax bug.
- **Next:** user runs one live voice call with `VOICE_DEBUG=true` to confirm the exact `custom_llm_extra_body` field; CTO wires real Career DNA graph + proxies chat via authenticated backend.

### 🖥️ Temp UI + full localhost demo (~23:30)
- **Built:** `ui/coach-test.html` temp tester + webapp endpoints (`/brain/chat`, `/brain/history`, `/brain/profile`, `/brain/followup/outbox`). Chat uses Sonnet + memory; Career DNA folded into recall.
- **Demoed live on localhost** (real timescaledb container): junior QA persona → coach used Career DNA + remembered turns → 6-step dated 90-day QA→PM roadmap → biweekly follow-up consent → contextual accountability check-in. Driven in-browser, screenshotted.
- **How to run permanently:** apply `migrations/001_coaching.sql`, `docker compose up --build`, open `http://localhost:3000/coach-test.html` (API → :8000).
- **Note:** left a throwaway `coach_pg` container + brain on :8010 for the live demo; documented cleanup.

### 🧭 Coaching arc + follow-up + memory (~22:00)
- **Checked:** the "action plan + timeline + WhatsApp/webapp follow-up + answer-with-full-context" feature was **mostly NOT built** (designed in PRD only). Episodic memory was written but never read; no WhatsApp; no cadence/consent flow; only a generic action_plan text stub.
- **Built:** `brain_api/coaching/` — plans (structured, dated, persisted), cross-channel memory recall + turn recording, follow-up consent+cadence, pluggable WhatsApp (Twilio stub) + follow-up scheduler; 3 new DB tables; 7 endpoints; rewrote the coach system prompt to the full arc.
- **Verified:** live 90-day action plan via OpenRouter; followup options; converse still streams; DB paths degrade gracefully. App imports clean.
- **Blocker for live WhatsApp send:** need a provider account (Twilio or Meta Cloud API). Adapter interface is ready; awaiting user's provider choice.
- **Next:** user picks WhatsApp provider → wire creds + inbound webhook (so users can message the coach and get in-context replies).

### ⚡ M3 low-latency voice path (~19:00)
- **Done:** Built the streaming, mentor-only, fast-model voice path. New `voice_chat.py` (spoken prompt) + `stream_chat()` (streaming) + `/brain/converse/stream` (skips auditor+synthesis). Bridge now forwards tokens live to ElevenLabs. Config via `VOICE_FAST_PATH` / `VOICE_MODEL`.
- **Result:** **29s → 1.80s total / 1.36s TTFT (Haiku)**; Sonnet ~4.5s for higher quality. Quality holds — warm, concise, one question. Verified live.
- **Milestone:** M3 latency solved → 🟡.
- **Next:** wire ElevenLabs agent Custom LLM → bridge + public tunnel for a real spoken demo. Then M2 KB sync.

### 🔑 Live key testing (~16:00)
- **Done:** Wired real OpenRouter + ElevenLabs keys into `.env`. Ran brain_api + voice service locally and tested end-to-end.
- **Results:** (1) ✅ OpenRouter fully works — real coach reply through the whole chain. (2) ⚠️ ~29s/turn latency (Opus mentor + auditor + synthesis) — the key blocker for voice. (3) ⛔ ElevenLabs key missing `convai_write` permission → can't mint signed URL. (4) 🔧 Fixed the adapter to degrade gracefully (200 + note) instead of 500.
- **Blockers:** user must grant ElevenLabs convai permission; latency needs an M3 fast-path (mentor-only, faster model, streaming).
- **Next:** build M3 low-latency voice path + streaming; user fixes ElevenLabs key.

### 🔀 OpenRouter switch + CTO handoff (~12:00)
- **Done:** (1) Switched the brain's LLM to **OpenRouter** via a drop-in shim (`brain_api/llm_client.py` + copy in `career_dna_service`) — env-driven (`LLM_PROVIDER`), default Anthropic, no call-site logic changed. Converted 10 call sites; research agent stays on Anthropic (tool-calling). Wired env into `.env.example` + `docker-compose.yml`. (2) Wrote `voice_agent_service/INTEGRATION.md` — the CTO handoff guide.
- **Verified:** all changed files compile; shim constructs + maps models; **full `brain_api.main` imports under both providers**. Live OpenRouter call needs a key.
- **Decisions:** OpenRouter provider switch → `08_DECISIONS.md`.
- **Blockers:** need `OPENROUTER_API_KEY` (user); ElevenLabs account (user).
- **Next:** M2 KB sync (buildable) or user wires OpenRouter + ElevenLabs keys.

## 2026-07-08

### 🔨 Build session (~17:00)
- **Done:** Traced the exact Brain integration path (`/brain/invoke` + `mentor_session` → `MentorAgent`; Career DNA narrative endpoint). Built the entire `voice_agent_service` (16 files): provider abstraction + ElevenLabs adapter, `brain_bridge` OpenAI-compatible endpoint, HMAC session tokens, Career DNA retriever, audio tagger. Wired into `docker-compose.yml` (port 8002) + `.env.example`.
- **Verified:** Booted with uvicorn; `/health`, session start+verify roundtrip, and `/v1/chat/completions` (JSON + SSE streaming) all correct. Bridge returned graceful fallback since full stack wasn't up — contract proven.
- **Fix:** Header annotations → `Optional[str]` for Python <3.10 FastAPI eval.
- **Milestone:** M1 advanced to 🟡 ~80% (skeleton complete; e2e round-trip pending).
- **Next:** `docker compose up` full stack with `ANTHROPIC_API_KEY` → confirm real MentorAgent reply through the bridge; then M0 ElevenLabs spike.

### ✅ E2E verification (~18:00)
- **Done:** Ran `brain_api` + `voice_agent_service` together locally (real `.env`). Proved the full chain: bridge `/v1/chat/completions` → `/brain/invoke` (`mentor_session`) → `MentorAgent` → real Anthropic `claude-opus-4-8` call.
- **Result:** Wiring 100% works. Only failure = Anthropic **credit balance too low** (external billing, not code). Graceful fallback behaved correctly.
- **Improvement:** bridge now logs the real failure cause.
- **Milestone:** **M1 ✅ COMPLETE** (integration proven).
- **Blocker for live replies:** user must top up Anthropic credits.
- **Next:** M0 ElevenLabs spike (voice) + M4 web widget.

### 🎨 Web widget build (~19:00)
- **Done:** Built the embeddable `<voice-coach>` Web Component (`voice_agent_service/widget/`): framework-agnostic, Shadow DOM, calls `/voice/session/start`, loads ElevenLabs SDK on demand, prod (`token-endpoint`) vs dev (`user-id`) auth, `statechange` events. Added demo page + README + launch config.
- **Verified live (browser):** mic renders, click → `connecting` → `POST /voice/session/start` 200 (CORS ok) → honest "Voice not configured" state. Screenshot captured.
- **Milestone:** M4 → 🟡 (widget done; live call waits on ElevenLabs).
- **Next:** M2 KB sync (buildable) or wait on user for ElevenLabs + Anthropic credits.

### 🌙 Day-end (~21:00)
- **Done today:**
  - Researched voice-agent landscape (ElevenLabs, Cartesia, OpenAI Realtime, Vapi, LiveKit, Pipecat).
  - Confirmed existing Job Genie brain in codebase (`MentorAgent`, `career_dna_service`) — voice is an I/O layer, not a new brain.
  - Locked 3 core decisions: web widget · ElevenLabs Agents + Custom LLM · hybrid knowledge.
  - Designed the modular `voice_agent_service` architecture (provider abstraction, brain_bridge, retriever, tagger).
  - Built this project command center + tracking system (9 files).
- **Decisions:** 4 logged → see `08_DECISIONS.md`.
- **Changes logged:** tracking system created → `04_CHANGES_LOG.md`.
- **Improvements:** none yet (nothing to improve); backlog seeded → `05_IMPROVEMENTS.md`.
- **Milestone movement:** none complete; M1 is next → `07_MILESTONES.md`.
- **Blockers:**
  - Need ElevenLabs API key from user (for `.env`).
  - Need to confirm exact `MentorAgent` call path + SaaS auth mechanism.
- **First action tomorrow:** Scaffold `voice_agent_service/` skeleton + `brain_bridge.py` OpenAI-compatible endpoint (Phase 1, M1).

### 🕐 Midday (~13:00)
- **Morning progress:** Planning conversation — clarified requirements, explored providers, asked & got the 3 key decisions.
- **Blockers:** none.
- **Afternoon focus:** Lock architecture + stand up this tracking folder.
