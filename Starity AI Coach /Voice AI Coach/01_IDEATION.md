# 💡 Ideation — Vision, Concept & Options Explored

**Last updated:** 2026-07-09

---

## ⭐ VISION AS IT STANDS NOW (2026-07-09)
> People come to the platform and get a **solution to their career problem** — delivered in
> chat or voice — that includes a **plan followed by a step-by-step, dated roadmap**, with the
> coach acting as an **accountability partner** (WhatsApp voice notes/chat or webapp) until it's done.

The agent is **dual-purpose**: during **onboarding** it *builds* the Career DNA (deep-dive
interview → graph writes); during **ongoing use** it *consumes* the Career DNA to coach. Same
agent, two modes. The Career DNA graph is the CTO's advanced Career Intelligence layer; this
product is the conversational surface + coaching brain on top of it.

**Built so far:** human voice (ElevenLabs) + text, memory across channels, LLM-drafted dated
roadmaps, consented accountability follow-ups (Meta WhatsApp), opaque-token security, and a
4-page brand UI (Coach + Professional Profile + Resume Optimizer + Career Analytics) in the
JobGenie design system (wine-red #7D1739, DM Sans). See `03_ARCHITECTURE.md` and `WORKFLOW.html`.

---

## The vision (one line — original)
> A warm, human-sounding AI career coach you can *talk to* — "a real human on a call, Alexa-class minimum, never robotic" — that plugs into the Job Genie SaaS as a modular, plug-and-play voice layer.

## What it must be
- **Sounds human** — neural expressive TTS only; concatenative/robotic voices banned.
- **Audio Tags** — expressive delivery control (`[warm]`, `[excited]`, `[thoughtful]`, `[reassuring]`).
- **Knowledge base** — grounded in a coaching corpus AND the user's own Career DNA.
- **Modular / plug-and-play** — drops into the larger SaaS with no provider lock-in.

## Core insight that shapes everything
Job Genie **already has the brain**: `brain_api.MentorAgent` (Opus-class career coach) backed by `career_dna_service` (Neo4j graph + embeddings + memory). So the voice agent is **NOT a new brain** — it is an **ears + mouth + turn-taking layer** at the surface boundary. Voice is I/O, not cognition. Transcript is the canonical record; all extraction/audit/memory run on text, identical to text mode.

---

## Options explored

### TTS / voice quality
| Provider | Human-ness | Audio Tags | Latency | Verdict |
|----------|-----------|-----------|---------|---------|
| **ElevenLabs** | Best-in-class | ✅ Only one (v3) | Flash v2.5 ~75ms | **CHOSEN** |
| Cartesia (Sonic) | Very natural | ❌ | Very low | Strong swap-in later |
| OpenAI Realtime | Good | ❌ | Native S2S | Fallback |
| PlayHT / Rime / Hume | Situational | ❌ (Hume = emotion) | Varies | Niche |

### Conversational platform (STT+LLM+TTS+turn-taking bundled)
| Option | Notes | Verdict |
|--------|-------|---------|
| **ElevenLabs Agents Platform** | Voice + KB + tools/webhooks + Twilio + Custom LLM | **CHOSEN** |
| Vapi | Provider-agnostic orchestration, great telephony | Considered |
| LiveKit Agents / Pipecat | Open-source, self-hosted, max control | Path B (later, if needed) |

### Build approaches weighed
- **Path A — Managed platform (ElevenLabs Agents, Custom LLM mode):** fastest to demo, best voice, native audio tags + KB. Our brain stays in control via webhook. **← chosen.**
- **Path B — Self-hosted framework (LiveKit/Pipecat):** full control, cheaper at scale, but weeks more engineering. Kept open via our provider-abstraction layer.

## Why the abstraction layer matters
No provider name appears in product code. Everything talks through a `VoiceProvider` interface, so ElevenLabs → Cartesia (or → self-hosted) is a one-adapter swap. This is what makes it truly plug-and-play and lock-in-free.

---

## Design constraints inherited from the PRD mindmaps
- **Persona:** ONE named coach voice per language; consistent across app ↔ WhatsApp; voice IS the personality made audible. Languages at launch: Indian-English, Hindi, top regional.
- **Conversation dynamics:** barge-in (<200ms stop), backchannels ("mm-hm"), thinking sounds — never dead air.
- **Launch gates:** MOS ≥ 4.3; ≥80% blind listeners "sounds like a person"; eval suite for pronunciation, latency, barge-in, WER on accented + code-switched sets.
- **Economics:** "Buy, don't build" — per-minute cost outside LLM budget → premium/capped tier.

## Ideas parked for later (not now)
- WhatsApp voice notes → same STT pipeline (product wants it; out of scope for first slice).
- Multi-language regional voices.
- Voice-driven Career DNA deep-dive interview (R1→R3 from user journey).
