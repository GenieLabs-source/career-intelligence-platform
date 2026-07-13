# 🏗️ Architecture — Voice AI Coach

**Last updated:** 2026-07-09
**Status:** Built & verified (voice + chat + coaching + brand UI). Remaining: Career DNA plug-in (CTO) + onboarding mode.

---

## ⭐ CURRENT ARCHITECTURE (2026-07-09) — read this first

**The product is now a full coaching platform, not just a voice layer.** The sections below
(from day 1) describe the original voice design and are still true for the voice path.

### Layers
- **Surface (I/O):** `voice_agent_service` — ElevenLabs STT/TTS/turn-taking + the OpenAI-compatible
  bridge (`/v1/chat/completions`) + session security. The `<voice-coach>` widget + 4 brand UI pages (`ui/`).
- **Reasoning (the "Brain"):** `brain_api` — orchestrates but does **not** think; every reply/plan/
  check-in is authored by an **LLM (Claude via OpenRouter)**. Modules: `voice_chat.py` (fast streaming
  voice), `coaching/reply.py` (memory-aware text), `coaching/plans.py` (dated roadmap), `coaching/followup.py`
  + `coaching/scheduler.py` (accountability), `coaching/messaging/` (WhatsApp Meta/Twilio), `coaching/memory.py`
  (cross-channel recall + transcript writes + Career DNA profile).
- **Data (the moat):** Career DNA graph (`career_dna_service`, Neo4j + vectors) — the CTO's advanced
  Career Intelligence layer.

### The agent has TWO modes
- **Coaching (consumer):** reads Career DNA → advises, drafts dated roadmap, holds accountable. ✅ built.
- **Onboarding (producer):** R1→R3 deep-dive whose transcript feeds ingestion → builds Career DNA. ⏳ remaining.

### Three integration seams (CTO)
① Career DNA **read** (`CAREER_DNA_SERVICE_URL` + `/career-dna/narrative/{id}`) ·
② Reasoning (`BRAIN_API_URL`: `/brain/converse/stream`, `/brain/chat`, `/brain/plan/generate`) ·
③ Career DNA **write** (onboarding transcripts → ingestion pipelines).

### Security
Opaque, short-lived, Redis-stored voice session tokens (no PII in transit); `BRIDGE_SHARED_SECRET`
gates the public bridge; brain stays internal; identity never trusted from the client.

### Data flow (coaching turn)
`user → ElevenLabs/widget → bridge (resolve token→person_id) → brain (recall Career DNA + memory →
LLM reply / plan) → persist (Postgres) → deliver`. See `WORKFLOW.html` for the visual swimlane.

---

## Guiding principle (original, still true for voice I/O)
> **Voice lives at the surface boundary — I/O, not cognition.** ElevenLabs is only ears + mouth + turn-taking. The existing `MentorAgent` is the brain. Transcript is the canonical record.

## End-to-end flow
```
Your SaaS web app
  └─ <VoiceCoach/> widget ──WebRTC──▶ ElevenLabs Agent
                                        │  (STT + turn-taking + human TTS)
             ┌──────────────────────────┴───────────────────────────┐
             │ Custom-LLM webhook              Managed KB (domain corpus)
             ▼                                                        │
  voice_agent_service (NEW FastAPI microservice)                     │
    • session/manager      → mints token, auth handoff from SaaS     │
    • orchestration/brain_bridge → OpenAI-compatible endpoint,       │
    •                              forwards to brain_api.MentorAgent ◀┘
    • knowledge/retriever  → pulls user grounding from career_dna_service
    • audio_tags/tagger    → annotates [warm]/[thoughtful] before TTS
    • providers/elevenlabs → behind VoiceProvider interface
             │
             ▼
  Transcript ──▶ career_dna_service memory  (coaching compounds over time)
```

## Proposed service layout (new microservice, mirrors `brain_api`)
```
voice_agent_service/
├── main.py                     # REST + WebSocket: session start, token mint, webhook sink
├── Dockerfile                  # added to docker-compose.yml alongside brain_api
├── requirements.txt
├── providers/
│   ├── base.py                 # VoiceProvider interface: STT, TTS, RealtimeSession
│   ├── elevenlabs.py           # default adapter
│   ├── cartesia.py             # swap-in stub (later)
│   └── registry.py             # picks provider from config/env
├── orchestration/
│   └── brain_bridge.py         # /v1/chat/completions → brain_api.MentorAgent
├── knowledge/
│   ├── kb_sync.py              # push domain corpus → ElevenLabs managed KB
│   └── retriever.py            # Career DNA grounding from career_dna_service
├── audio_tags/
│   └── tagger.py               # inject expressive tags into TTS-bound text
└── session/
    └── manager.py              # session state, SaaS auth handoff, transcript → memory
```

## Key integration contracts
- **ElevenLabs Custom LLM** expects an **OpenAI-compatible** `POST /v1/chat/completions` (streaming). `brain_bridge` implements this shape and translates to/from `MentorAgent`.
- **Grounding:** before each `MentorAgent` call, `retriever` fetches Career DNA context for the authenticated user and injects it into the system/context. Managed KB handles generic domain Q&A.
- **Auth handoff:** SaaS issues a short-lived session token → `session/manager` maps token → user_id → Career DNA scope.
- **Memory:** every finalized transcript turn is written back to `career_dna_service` (episodic memory), identical to text-mode.

## The latency vs expressiveness rule
- **Live conversational turns:** ElevenLabs **Flash v2.5** (~75ms TTFB) — meets the <1.2s p90 gate.
- **Scripted / async moments** (greeting, encouragement lines, summary readouts): **v3 + Audio Tags** for maximum warmth.
- `tagger` emits a small curated tag set mapped to coaching moments (encourage / challenge / empathize / celebrate) — not free-form model tagging, to keep control.

## Performance targets (from PRD mindmap — these are launch gates)
- Speech-end → first audio: **< 1.2s (p90)**; TTS TTFB **< 300ms**.
- Barge-in: coach stops **< 200ms**.
- MOS **≥ 4.3**; **≥ 80%** blind listeners say "sounds like a person".
- STT robust to **Indian accent + Hinglish** code-switching; word-level timestamps for evidence citation.

## Non-negotiables
- No provider name in product code — everything via `VoiceProvider`.
- No secrets committed — keys live in `.env` (gitignored).
- Grounding rule inherited from brain: zero-citation answers are blocked.
