# Voice AI Coach — Integration Guide (for the engineering team / CTO)

This is a **self-contained voice layer** you can plug into the primary product. It adds
"talk to your coach" without changing your core app. Reasoning stays in your Brain;
this service is only **ears + mouth + turn-taking + session auth**.

---

## 1. What you're getting

| Artifact | Path | What it is |
|----------|------|------------|
| Microservice | `voice_agent_service/` | FastAPI service (Docker), port **8002** |
| Embed widget | `voice_agent_service/widget/` | Framework-agnostic `<voice-coach>` Web Component + demo + README |
| Compose block | `docker-compose.yml` → `voice_agent_service` | Ready to run alongside the stack |
| LLM provider switch | `brain_api/llm_client.py`, `career_dna_service/llm_client.py` | Anthropic **or** OpenRouter via one env var |

It's modular: swap the voice provider (ElevenLabs → Cartesia → self-hosted) by adding one
adapter in `providers/`; **no provider name appears in the product frontend or backend**
except inside this service and the widget file.

---

## 2. Architecture (how it plugs in)

```
Primary product (web)
  └─ <voice-coach token-endpoint="/api/voice/session">   ← your page embeds this
        │  WebRTC (browser SDK)
        ▼
   ElevenLabs Agent  (STT + turn-taking + human TTS + Audio Tags + managed KB)
        │  "Custom LLM" webhook, OpenAI-compatible
        ▼
   voice_agent_service  (THIS)                        port 8002
        ├─ /v1/chat/completions   ← ElevenLabs calls this
        ├─ /voice/session/start   ← your backend calls this (auth handoff)
        └─ /voice/session/verify
        │  HTTP → BRAIN_API_URL
        ▼
   brain_api  /brain/invoke  (request_type=mentor_session → MentorAgent)
        │
        └─ LLM via llm_client → Anthropic OR OpenRouter (env-selected)
   Career DNA grounding pulled from career_dna_service before each turn.
```

Two integration seams the product owns:
1. **Session endpoint** on your backend (`/api/voice/session`) — authenticates the user and
   calls `POST {voice_service}/voice/session/start` with their `person_id`.
2. **Widget tag** on the page.

Everything else is contained in this service.

---

## 3. Run it

Full stack (from repo root):
```bash
cp .env.example .env      # fill in keys
docker compose up --build
# voice service → http://localhost:8002/health
```

Standalone (if the primary product hosts the Brain elsewhere), point it at your Brain:
```bash
docker build -f voice_agent_service/Dockerfile -t voice-coach .
docker run -p 8002:8002 \
  -e BRAIN_API_URL=https://your-brain.internal \
  -e CAREER_DNA_SERVICE_URL=https://your-career-dna.internal \
  -e VOICE_PROVIDER=elevenlabs \
  -e ELEVENLABS_API_KEY=... -e ELEVENLABS_AGENT_ID=... -e ELEVENLABS_VOICE_ID=... \
  -e SESSION_SIGNING_SECRET=$(openssl rand -hex 32) \
  voice-coach
```

The service is **stateless** (session tokens are HMAC-signed, not stored) → scale horizontally
behind a load balancer. Only requirement: it must be reachable from ElevenLabs' cloud (public
URL or tunnel) for the Custom LLM webhook.

---

## 4. Environment variables

| Var | Required | Purpose |
|-----|----------|---------|
| `BRAIN_API_URL` | yes | Where `/brain/invoke` lives (default `http://brain_api:8000`) |
| `CAREER_DNA_SERVICE_URL` | yes | Career DNA grounding source |
| `VOICE_PROVIDER` | yes | `elevenlabs` (default) |
| `ELEVENLABS_API_KEY` | for live voice | ElevenLabs key |
| `ELEVENLABS_AGENT_ID` | for live voice | The Custom-LLM agent id |
| `ELEVENLABS_VOICE_ID` | for scripted TTS | Chosen coaching voice |
| `SESSION_SIGNING_SECRET` | prod | HMAC secret for session tokens — **set a strong value** |
| `SESSION_TTL_SECONDS` | no | Session token lifetime (default 1800) |

LLM provider (set on `brain_api` / `career_dna_service`, see §6): `LLM_PROVIDER`,
`OPENROUTER_API_KEY`, `OPENROUTER_MODEL_*`.

---

## 5. The two integration seams (code the product team writes)

**A. Backend session endpoint** (example, any framework):
```
POST /api/voice/session         (authenticated — your existing auth)
  → resolve current user's person_id
  → POST {VOICE_SERVICE}/voice/session/start  { "user_id": person_id }
  → return that JSON to the browser unchanged
```
This keeps the real user id server-side; the browser never sees it.

**B. Widget** (any page):
```html
<script type="module" src="/assets/voice-coach-widget.js"></script>
<voice-coach token-endpoint="/api/voice/session"></voice-coach>
```
Works in plain HTML, React (19+ directly; earlier via ref), Vue, Svelte. It emits a
`statechange` event (`idle · connecting · listening · speaking · error`) to sync your UI.
Full details in `widget/README.md`.

---

## 6. LLM provider — Anthropic or OpenRouter

Selected by `LLM_PROVIDER` on the **brain** services (not this service):

```
LLM_PROVIDER=openrouter
OPENROUTER_API_KEY=sk-or-...
OPENROUTER_MODEL_FRONTIER=anthropic/claude-opus-4.8     # verify slugs at openrouter.ai/models
OPENROUTER_MODEL_REASONING=anthropic/claude-sonnet-4.6
OPENROUTER_MODEL_TRIAGE=anthropic/claude-haiku-4.5
```

`brain_api/llm_client.py` is a drop-in shim: it exposes the same interface the code already
uses (`.messages.create(...)` → `.content[0].text`) and routes to OpenRouter's
OpenAI-compatible API when selected. Default is `anthropic` (unchanged behavior).

**Known limitation:** the **research agent** (`brain_api/agents/research.py`) uses
Anthropic-native tool-calling, which the shim does not translate. Keep an Anthropic key set
for that agent, or extend the shim to map tools → OpenAI tool format. The coach path
(`mentor_session`) does **not** use tools and runs fully on OpenRouter.

---

## 7. Wiring ElevenLabs (one-time)

1. ElevenLabs → Conversational AI → create an **Agent**.
2. LLM → **Custom LLM** → URL that resolves to this service's `/v1/chat/completions`
   (public URL or tunnel; the service must be reachable from ElevenLabs' cloud).
3. Pick/clone a voice; optionally attach a Knowledge Base (domain corpus).
4. Copy Agent ID + Voice ID into env; restart. `/health` should show `provider_ready: true`.

---

## 8. Security checklist for production
- [ ] Set a strong `SESSION_SIGNING_SECRET` (32+ random bytes).
- [ ] Tighten CORS in `voice_agent_service/main.py` from `*` to your SaaS origin.
- [ ] Terminate TLS in front of the service; keep `BRAIN_API_URL` on a private network.
- [ ] Secrets via your secrets manager, never committed.
- [ ] Rate-limit `/voice/session/start` at your backend (it's behind your auth already).

---

## 9. Status / what's verified
- ✅ `/v1/chat/completions` (JSON + SSE streaming) — the OpenAI shape ElevenLabs consumes.
- ✅ `bridge → brain_api → MentorAgent → LLM` proven end-to-end (Anthropic; only billing gated it).
- ✅ Widget verified in browser (session call, CORS, graceful states).
- ✅ OpenRouter switch: full app imports on both providers; live call needs an OpenRouter key.
- ⏳ Live voice: needs the ElevenLabs agent configured (§7).

---

## 10. UPDATE (2026-07-09) — full coaching product + Career DNA integration

Since §1–9 were written, the product grew from a voice layer into a full coaching product.
This section is the current, complete integration picture for the CTO.

### 10.1 What the product now does
- **Coaching (consumer of Career DNA):** memory-aware chat + low-latency voice (~1.8s), a
  structured **dated roadmap** generated by the LLM, and an **accountability** loop
  (consented follow-ups on WhatsApp/webapp at a chosen cadence). Cross-channel memory —
  voice, chat and WhatsApp share one transcript.
- **Onboarding (producer of Career DNA):** the *same* agent can run the R1→R3 deep-dive
  interview; its transcript feeds your ingestion pipelines to build the graph. (Prompt +
  transcript-forwarding is the remaining build — see 10.3.)

### 10.2 The THREE seams your CTO connects
| Seam | Flow | Env / endpoint | Point it at |
|------|------|----------------|-------------|
| ① Career DNA **read** | `GET /career-dna/narrative/{person_id}` | `CAREER_DNA_SERVICE_URL` | your Career DNA graph |
| ② Reasoning (**Brain**) | `/brain/converse/stream`, `/brain/chat`, `/brain/plan/generate` | `BRAIN_API_URL` | your advanced Brain (implement or wrap these 3) |
| ③ Career DNA **write** | every transcript turn (`coaching/memory.write_turn`) | — | your ingestion (`discovery/canonicalizer/behavioral` pipelines) |

The agent is the **surface layer** (ears/mouth/turn-taking/memory/security). Your Brain is
the reasoning backend; your graph is the data; your ingestion turns onboarding conversations
into Career DNA.

### 10.3 New backend surface (in `brain_api`)
- `coaching/plans.py` — LLM-drafted structured plan (`POST /brain/plan/generate`, `GET /brain/plan/{id}`).
- `coaching/memory.py` — cross-channel recall + `write_turn` (seam ③ tap) + Career DNA profile store.
- `coaching/followup.py` + `coaching/scheduler.py` — consent/cadence + check-in scheduler.
- `coaching/messaging/` — WhatsApp providers (**Meta Cloud API** default, Twilio alt) behind one interface.
- `coaching/reply.py`, `voice_chat.py` — memory-aware coach reply (text + streaming voice).
- Webapp endpoints: `/brain/chat`, `/brain/history/{id}`, `/brain/profile`, `/brain/record-turn`, `/brain/followup/*`.
- DB: `coaching_plans`, `followup_preferences`, `followup_outbox` (migration `infra/postgres/migrations/001_coaching.sql`).

### 10.4 Voice identity security (multi-user)
Identity is resolved from an **opaque, short-lived, Redis-stored session token** minted by
`/voice/session/start` after your auth — never a client-supplied id. The public bridge
requires `BRIDGE_SHARED_SECRET` (set it as a custom header on the ElevenLabs Custom LLM).
ElevenLabs forwards the token via **`custom_llm_extra_body`** (enable "Custom LLM extra body"
on the agent); confirm the exact field on one live call with `VOICE_DEBUG=true`.

### 10.5 Front-end (brand UI, `ui/`)
Four pages in the JobGenie design system (wine-red `#7D1739`, DM Sans): `coach.html`,
`profile.html` (Professional Profile), `resume.html` (Resume Optimizer),
`analytics.html` (Career Analytics). Shared left-nav app shell. Data is demo placeholder →
bind to seam ①. Serve behind your app; browser talks only to your authenticated backend
(which proxies to `brain_api`, kept internal).

### 10.6 To enable the onboarding (Career-DNA-building) mode — remaining work
1. Add an onboarding coach prompt (deep-dive R1→R3) selectable per session.
2. Forward finalized transcripts to your ingestion endpoint (the agent already emits every turn).
3. Your pipelines write graph nodes (confidence + evidence). Coaching mode then reads them (seam ①).
