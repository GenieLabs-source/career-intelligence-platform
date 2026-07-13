# 🧠 Memory State — Where We Stand RIGHT NOW

> **Read this first, every session.** It is the live snapshot of the project.
> **Last updated:** 2026-07-09 (coaching arc + follow-up + memory built) · by: Claude session

## 🧭 NEW: Coaching feature (action plans + follow-up + cross-channel memory)
Built `brain_api/coaching/` — structured **action plans with timelines** (verified live via OpenRouter), **cross-channel memory recall** (coach now answers with full context on voice/webapp/WhatsApp; previously episodic memory was written-only), **follow-up consent + cadence** (webapp/whatsapp, daily→biweekly), a **pluggable WhatsApp provider** (Twilio adapter, stub-safe) + a **follow-up scheduler**. 3 new DB tables, 7 endpoints, rewritten coach system prompt. **Live WhatsApp send + inbound webhook pending a provider account (Twilio vs Meta Cloud API — user decision).**

## 🔑 LIVE TEST RESULTS (2026-07-09, real keys)
- ✅ **OpenRouter WORKS.** Key valid; all 3 model slugs (opus-4.8 / sonnet-4.6 / haiku-4.5) return 200. **Real MentorAgent coach reply flowed end-to-end** through bridge → brain → OpenRouter. This is proven.
- ✅ **LATENCY SOLVED (M3).** Built a streaming, mentor-only, fast-model voice path (skips auditor+synthesis). **29s → 1.80s total / 1.36s TTFT with Haiku** (Sonnet ~4.5s TTFT if higher quality wanted). Tokens stream brain → bridge → ElevenLabs. Config: `VOICE_FAST_PATH=true`, `VOICE_MODEL=claude-haiku-4-5-20251001`.
- ✅ **ElevenLabs signed URL WORKS** (fixed 2026-07-09). User set the `ElevenAgents` scope to **Write** (= `convai_write`). `/voice/session/start` now returns a live `wss://` connection_url → the widget can open a live voice call.
  - ⏭️ **Remaining for true end-to-end with OUR brain:** the ElevenLabs agent (`agent_1401kx1hhjgee6w8wyt6ez8ypgyb`) must have **Custom LLM → our bridge `/v1/chat/completions`**, and the bridge must be reachable from ElevenLabs' cloud (public tunnel like ngrok, or deployed). Until then the agent uses its own dashboard-configured LLM, not the MentorAgent + Career DNA.
  - ℹ️ Account is **free tier** — watch for ConvAI minute limits on live calls.

---

## 🎯 Current Position
**Phase:** Phase 1 / M1 — `voice_agent_service` built AND **integration proven end-to-end**.
**Confidence:** Very high. Full chain works; the only failure was external (Anthropic billing).

> ⚠️ **EXTERNAL BLOCKER — user action:** LLM billing. We switched the brain to **OpenRouter**
> (`LLM_PROVIDER=openrouter`) to avoid the Anthropic credit block. **Add an `OPENROUTER_API_KEY`
> to `.env`** (and verify model slugs at openrouter.ai/models) to get live coach replies.
> Keep an Anthropic key too — the research agent (tool-calling) still uses it.

We have:
- ✅ A clear vision + three core decisions locked (see `08_DECISIONS.md`).
- ✅ Provider landscape researched (ElevenLabs chosen, alternatives mapped).
- ✅ Existing brain confirmed + integration path traced: `POST /brain/invoke` with `request_type="mentor_session"` → `MentorAgent`; grounding via `career_dna_service` `GET /career-dna/narrative/{person_id}`.
- ✅ **`voice_agent_service/` built** (16 files) in the Brain repo: FastAPI, provider abstraction (ElevenLabs adapter), `brain_bridge` OpenAI-compatible endpoint, session manager (HMAC tokens), Career DNA retriever, audio tagger.
- ✅ **Smoke-tested locally:** `/health`, session start+verify roundtrip, and `/v1/chat/completions` (both non-streaming JSON and SSE streaming) all return correct shapes.
- ✅ Wired into `docker-compose.yml` (service `voice_agent_service`, port 8002) + `.env.example`.
- ✅ **END-TO-END PROVEN:** ran `brain_api` + `voice_agent_service` together; a coaching message POSTed to the bridge flowed → `/brain/invoke` → `MentorAgent` → real Anthropic `claude-opus-4-8` call. Chain works; call rejected only at billing (see blocker above). Bridge now logs the real cause on failure.
- ❌ ElevenLabs account / API key not yet wired (service boots without it — `provider_ready:false`).

## 👉 NEXT ACTION (start here next session)
1. **[BUILD — the one thing left for a live demo] Wire the ElevenLabs agent to our brain.** Set the agent's **Custom LLM → the bridge's `/v1/chat/completions`**, and expose the bridge publicly (ngrok `http 8002` for dev, or deploy). Then a real spoken call hits our MentorAgent at ~1.8s.
2. **M2 knowledge sync (buildable):** `knowledge/kb_sync.py` to push Knowledge Bank corpus → managed KB.
3. **[CTO] Hand off:** point CTO at `voice_agent_service/INTEGRATION.md`.

Solved so far: OpenRouter (live), ElevenLabs signed URL (live), **latency 29s→1.8s (M3)**. Remaining before a live spoken demo = just #1 (agent Custom LLM + public tunnel).

Blockers:
- [ ] **Anthropic credits too low** (external — user to top up). This is the one thing stopping live replies.
- [ ] ElevenLabs API key + Custom LLM agent → set `ELEVENLABS_API_KEY` / `ELEVENLABS_AGENT_ID` / `ELEVENLABS_VOICE_ID`.
- [ ] Confirm how the SaaS authenticates users (session-token handoff is built; needs to map to real person_id).

---

## 🗺️ The plan at a glance (phases)
| Phase | Goal | Status |
|-------|------|--------|
| 0 | Spike: one spoken exchange via ElevenLabs → brain stub | ⬜ Not started |
| 1 | Build `voice_agent_service` skeleton + `brain_bridge` | ✅ Done — e2e integration proven (billing-blocked only) |
| 2 | Knowledge wiring (managed KB + Career DNA RAG) | ⬜ Not started |
| 3 | Audio tags + turn-taking/latency polish | ⬜ Not started |
| 4 | Embed web widget + session-token auth into SaaS | ⬜ Not started |

---

## 🔒 Locked decisions (summary — full reasoning in 08_DECISIONS.md)
1. **Channel:** In-app / web widget (WebRTC/WebSocket).
2. **Build path:** ElevenLabs Agents Platform in **Custom LLM** mode (our `MentorAgent` stays the brain).
3. **Knowledge:** Hybrid — managed KB (domain corpus) + our Career DNA graph (personal grounding).

---

## 🏗️ System shape (one glance)
```
SaaS web widget ──WebRTC──▶ ElevenLabs Agent (STT + turn-taking + human TTS)
                               │
       Custom-LLM webhook ─────┴──▶ voice_agent_service ──▶ brain_api.MentorAgent
                                         │                        (+ Career DNA, memory)
       Managed KB (domain) ─────────────┘
       Transcript ──▶ career_dna_service memory
```

---

## ⚠️ Open risks / things to watch
- **Latency vs expressiveness tradeoff:** Audio Tags live in ElevenLabs **v3** (expressive); realtime uses **Flash v2.5** (fast). Use Flash for live turns, v3 for scripted moments. (See `03_ARCHITECTURE.md`.)
- **Voice quality gate (from PRD mindmap):** MOS ≥ 4.3, ≥80% blind listeners say "sounds like a person", speech-end→first-audio < 1.2s p90, barge-in stop < 200ms.
- **Indian-accent / Hinglish robustness** required for STT — validate during Phase 0 spike.
- **Cost:** per-minute voice cost sits outside the core LLM budget → likely a premium/capped feature.
