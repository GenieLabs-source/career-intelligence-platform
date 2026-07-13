# 🧭 Decision Log

> Every meaningful decision + the reasoning behind it. Newest at top.
> Format: date · decision · reasoning · alternatives rejected.

**Last updated:** 2026-07-09

---

## 2026-07-09 — Voice identity: opaque server-side session tokens (security)
**Decision:** Voice agent gets the same per-user Career DNA/memory as chat, but identity is resolved from an OPAQUE, short-lived, Redis-stored session token — never a client-supplied person_id.
**Flow:** SaaS backend authenticates → `/voice/session/start` mints a random token → `token→person_id` stored in Redis (TTL) → widget passes the token to ElevenLabs → ElevenLabs calls the bridge with the token → bridge resolves it server-side. The public bridge also requires a shared secret header (`BRIDGE_SHARED_SECRET`) so random callers are blocked.
**Why:** No PII/identity in transit (only an opaque token); forged/guessed ids can't impersonate; leaked token is short-lived + single-session; brain stays internal-only.
**Verified:** 401 without secret; anonymous without token; correct Career DNA with a real token; bogus token → nobody.
**Open (needs 1 live test):** exact ElevenLabs field that forwards the token to the Custom LLM body (bridge reads several locations defensively). Also: move the chat path to the same token auth (currently trusts user_id — fine only because brain is internal + proxied by the authenticated SaaS backend).

## 2026-07-09 — WhatsApp provider: Meta Cloud API
**Decision:** Use Meta's WhatsApp Cloud API (Graph API) for follow-up send + inbound coach messaging.
**Reasoning:** Lower cost at scale, direct from Meta, no middleman. Built behind the same `MessagingProvider` interface as the (also-built) Twilio adapter, so it's swappable via `WHATSAPP_PROVIDER`.
**Requires (user):** Meta Business verification, a WhatsApp number, `WHATSAPP_PHONE_NUMBER_ID` + `WHATSAPP_ACCESS_TOKEN` + `WHATSAPP_VERIFY_TOKEN`, and pointing Meta's webhook at `/whatsapp/webhook`.
**Rejected:** Twilio (easier start, higher cost — kept as an alternate adapter).

## 2026-07-09 — LLM provider: OpenRouter (switchable, default Anthropic)
**Decision:** Route the brain's LLM calls through OpenRouter instead of Anthropic direct, via an env switch `LLM_PROVIDER=openrouter`.
**Reasoning:** Avoids the Anthropic billing block, gives access to many models behind one OpenAI-compatible API + one balance. Implemented as a drop-in shim (`llm_client.py`) mimicking the Anthropic response shape, so no call-site logic changed. Default stays `anthropic` → zero behavior change unless flipped.
**Scope:** All non-tool LLM calls in `brain_api` + `career_dna_service`. **Exception:** the research agent uses Anthropic-native tool-calling and stays on Anthropic (documented). The coach path (`mentor_session`) is tool-free and runs fully on OpenRouter.
**Rejected:** Rewriting every call site (risky); OpenAI SDK dependency (used httpx instead).

## 2026-07-08 — Knowledge source: Hybrid (managed KB + Career DNA)
**Decision:** Coach knowledge comes from BOTH a managed KB (generic coaching corpus) AND the user's own Career DNA graph.
**Reasoning:** Managed KB answers domain questions fast; Career DNA (Neo4j + embeddings, already built) makes answers personal — that personalization is the moat.
**Rejected:** KB-only (too generic), Career-DNA-only (we'd have to supply all domain knowledge ourselves).

## 2026-07-08 — Build path: ElevenLabs Agents + Custom LLM
**Decision:** Use ElevenLabs Agents Platform in "Custom LLM" mode as the first build path.
**Reasoning:** Only stack giving top-tier human voice + Audio Tags + managed KB out of the box. "Custom LLM" keeps our `MentorAgent` as the brain — ElevenLabs is only voice + turn-taking. Fastest to a real demo; keeps our moat.
**Rejected:** Self-hosted LiveKit/Pipecat (weeks more work — kept open via abstraction layer), Vapi (good, but weaker voice than ElevenLabs).

## 2026-07-08 — Channel: In-app web widget first
**Decision:** First surface is an in-app / web widget (WebRTC/WebSocket) inside the SaaS.
**Reasoning:** Lowest friction, no telephony/PSTN latency, fastest to ship. Phone (Twilio) and mobile SDK deferred.
**Rejected (deferred):** Phone/telephony, native mobile SDK.

## 2026-07-08 — Architecture principle: voice is I/O, not cognition
**Decision:** Voice layer sits at the surface boundary; the existing brain does all reasoning. Provider hidden behind a `VoiceProvider` interface.
**Reasoning:** Preserves the existing Career DNA moat, keeps text and voice modes identical downstream, and makes providers swappable (no lock-in) — satisfies the "plug-and-play / modular" requirement.
