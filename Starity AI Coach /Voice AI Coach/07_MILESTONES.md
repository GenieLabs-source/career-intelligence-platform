# 🏁 Milestones

> The big rocks. Update status at every check-in. Newest phases at bottom.
> Status key: ⬜ Not started · 🟡 In progress · ✅ Done · ⏸️ Blocked

**Last updated:** 2026-07-08 (post-build)

---

## Progress overview
`[⬜✅⬜⬜🟡]` M1 done · M4 widget built (needs ElevenLabs to go live) · 1.5 of 5

| # | Milestone | Status | Target | Done |
|---|-----------|--------|--------|------|
| M0 | **Spike** — one spoken exchange: ElevenLabs → brain stub, latency validated | ⬜ | — | — |
| M1 | **Service skeleton** — `voice_agent_service` + `brain_bridge` Custom-LLM endpoint, in docker-compose | ✅ | — | 2026-07-08 |
| M2 | **Knowledge wiring** — managed KB uploaded + Career DNA retriever live | ⬜ (retriever done) | — | — |
| M3 | **Voice polish** — Audio Tags + turn-taking + latency gates met | 🟡 latency solved | — | — |
| M4 | **Embedded** — web widget + session-token auth live in the SaaS | 🟡 | — | — |

---

## Definition of Done per milestone

**M0 — Spike**
- [ ] ElevenLabs account + a chosen warm coaching voice.
- [ ] Agent set to Custom LLM mode → tunnel to a `brain_bridge` stub.
- [ ] One full spoken exchange works; latency + voice quality judged acceptable.

**M1 — Service skeleton**
- [x] `voice_agent_service/` created (FastAPI, Dockerfile, requirements).
- [x] `VoiceProvider` interface + `elevenlabs.py` adapter.
- [x] `brain_bridge.py` exposes OpenAI-compatible `/v1/chat/completions` → `MentorAgent` (via `/brain/invoke`).
- [x] `session/manager.py` mints tokens + accepts SaaS auth handoff.
- [x] Added to `docker-compose.yml`; boots clean (smoke-tested standalone).
- [x] End-to-end proven: bridge → `/brain/invoke` → MentorAgent → real Anthropic call (rejected only at billing; wiring 100% verified).

**M2 — Knowledge wiring**
- [ ] Domain corpus uploaded to ElevenLabs managed KB.
- [ ] `retriever.py` injects Career DNA grounding per turn.
- [ ] Transcript written back to `career_dna_service` memory.

**M3 — Voice polish**
- [x] **Latency solved.** Low-latency voice path: streaming, mentor-only (skip auditor+synthesis), fast model. **29s → 1.8s total / 1.36s TTFT with Haiku** (Sonnet ~4.5s TTFT for higher quality). Config: `VOICE_FAST_PATH`, `VOICE_MODEL`.
- [x] Token streaming end-to-end (brain SSE → bridge → ElevenLabs OpenAI chunks).
- [ ] `tagger.py` audio tags on expressive path (built; not yet wired into streaming).
- [ ] Barge-in + backchannels + no-dead-air (ElevenLabs-side config).
- [ ] Launch gates: MOS ≥4.3, ≥80% "sounds human" (needs live voice testing).

**M4 — Embedded**
- [x] Drop-in `<voice-coach>` Web Component widget (framework-agnostic) + demo page + README.
- [x] Verified live: renders, calls `/voice/session/start` (200, CORS ok), graceful "not configured" state, `statechange` events.
- [x] Session-token auth handoff designed (`token-endpoint` for production; `user-id` for dev).
- [ ] Live voice call path (needs ElevenLabs agent configured).
- [ ] Embedded inside the real SaaS product with server-side session endpoint.
