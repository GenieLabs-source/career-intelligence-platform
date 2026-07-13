# 📈 Improvements & Optimization Backlog

> Improvements MADE (top) and the backlog of ideas to improve (bottom).
> An "improvement" = made something better that already existed (faster, cheaper, warmer, more robust).

**Last updated:** 2026-07-09

---

## ✅ Improvements made (2026-07-09)
- **Latency: 29s → ~1.8s / 1.36s TTFT** — added a streaming, mentor-only, fast-model voice path (`voice_chat.py`, `/brain/converse/stream`) bypassing auditor+synthesis. Config `VOICE_FAST_PATH`, `VOICE_MODEL` (Haiku live / Sonnet quality).
- **Cross-channel memory** — episodic memory was written but never read; added `recall_context` so the coach answers with full context on voice/chat/WhatsApp and never makes the user repeat themselves.
- **Security hardening** — replaced client-supplied person_id with opaque, short-lived, Redis-stored session tokens + `BRIDGE_SHARED_SECRET` on the public bridge (no PII in transit, no impersonation).
- **Graceful degradation** — ElevenLabs permission/HTTP errors return an actionable 200 note instead of 500; DB-down paths return nulls instead of crashing.
- **Brand cohesion** — unified all pages (Coach + 3 Profile screens) into the JobGenie design system; unified the Coach nav with the app shell so Profile is always reachable.
- **Cinematic voice UI** — replaced the bottom "Genie speaking" bar with a centered, audio-reactive sphere (ElevenLabs output-volume driven).

---

## 🗂️ Backlog — optimization ideas (prioritized)

### Voice quality & feel
- [ ] Tune curated Audio Tag set per coaching moment (encourage / challenge / empathize / celebrate).
- [ ] Add backchannels ("mm-hm", "got it") — light, tunable, to kill dead air.
- [ ] Thinking-sound / filler during brain latency so there's never silence.

### Latency
- [ ] Stream `MentorAgent` output token-by-token into TTS (speak while generating).
- [ ] Prompt-prefix caching on the brain side to cut TTFB.
- [ ] Measure & hit the gates: speech-end→first-audio <1.2s p90, TTS TTFB <300ms, barge-in <200ms.

### Knowledge / grounding
- [ ] Pre-compute Career DNA context per user to avoid per-turn graph latency.
- [ ] Hybrid retrieval ranking (managed KB vs Career DNA) so personal facts win when relevant.

### Cost
- [ ] Route live turns to Flash v2.5, reserve v3 for scripted moments (expressiveness only where it pays).
- [ ] Cap/premium-gate voice minutes (per-minute cost sits outside core LLM budget).

### Robustness
- [ ] Validate STT on Indian-accent + Hinglish code-switch sets (WER eval).
- [ ] Natural reading of ₹ / LPA / Cr amounts via SSML/prosody.
- [ ] Graceful fallback to text mode on voice-provider failure.
