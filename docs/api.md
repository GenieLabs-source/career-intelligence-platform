# Brain API — Endpoint Reference

Base URL (local): `http://localhost:8000`
Base URL (Career DNA internal): `http://localhost:8001`

For full contract snapshots with change history, see `docs/api-log/`.

---

## Public URL Mapping (production)

Internally each service listens on its own port with its own route prefix.
Publicly everything is served from `https://coach.starity.co` through
CloudFront, which routes by path to an ALB and **strips the routing prefix
before the request reaches the service**:

| CloudFront behaviour | Reaches | Service sees |
|---|---|---|
| `/api/brain*` | brain-api | path with `/api/brain` removed |
| `/api/career-dna*` | career-dna | path with `/api/career-dna` removed |
| `/api/voice*` | voice-agent | path with `/api/voice` removed |
| everything else | S3 (`starity-production-frontend-…`) | static UI |

The ALB itself does not route by path — it selects the target group from the
`X-Starity-Origin` and `X-Starity-Service` headers CloudFront attaches, so a
request that bypasses CloudFront is refused.

Because the prefix is stripped, **a route that already begins with its own
service segment needs that segment twice in the public URL**:

| Service route | Public URL |
|---|---|
| `GET /ready` (voice) | `https://coach.starity.co/api/voice/ready` |
| `POST /voice/session/start` | `https://coach.starity.co/api/voice/voice/session/start` |
| `GET /brain/profile-intelligence/{id}` | `https://coach.starity.co/api/brain/brain/profile-intelligence/{id}` |
| `GET /auth/config` (brain) | `https://coach.starity.co/api/brain/auth/config` |
| `POST /v1/chat/completions` (voice bridge) | `https://coach.starity.co/api/voice/v1/chat/completions` |

Getting this wrong returns `{"detail":"Not Found"}` with HTTP 404, which reads
like a broken deployment but is only a mis-built URL.

---

## Brain API (`brain_api` — port 8000)

### Authentication (`/auth/*`)

Two sign-in methods mint one browser session: an HttpOnly, SameSite=Lax
cookie signed with `AUTH_SESSION_SECRET`, plus a CSRF token the client sends
as `X-CSRF-Token` on every unsafe request. Career DNA verifies the same cookie.

| Route | Purpose |
|---|---|
| `GET /auth/config` | Which methods are on (`google_enabled`, `password_enabled`) and a one-time login `csrf_token`; sets the matching `job_genie_login_csrf` cookie |
| `POST /auth/google` | `{credential, csrf_token}` — verifies the Google ID token server-side |
| `POST /auth/signup` | `{email, password, name?, csrf_token}` — creates an email/password account and signs it in |
| `POST /auth/login` | `{email, password, csrf_token}` — signs an email/password account in |
| `GET /auth/me` | The current session: `user`, `csrf_token`, `provider`, `profile_exists` |
| `POST /auth/logout` | Clears the session; needs `X-CSRF-Token` |

Every successful sign-in returns the same body: `person_id`, `user`,
`csrf_token`, `expires_at`, and `profile_exists`, which tells the page whether
to open the saved profile or start onboarding without asking again.

Email/password rules:

- Passwords: 8–128 characters, NFKC-normalized, no composition rules, refused
  if on a common-password list or equal to the email. Stored as Argon2id
  (`m=19456, t=2, p=1`); an older hash is upgraded at the next sign-in.
- A wrong password and an unknown address both answer
  `401 {"detail": "Email or password is incorrect."}` in the same time.
- Sign-in is limited to 10 failures per address per 15 minutes and 100
  attempts per client address; sign-up to 20 per client address per hour.
  Over the limit answers `429` with `Retry-After`. Counters live in Redis
  when `REDIS_URL` is set. The client address is taken from
  `X-Forwarded-For` according to `AUTH_TRUSTED_PROXY_HOPS` (2 in production:
  CloudFront then the ALB).
- Sign-up answers `409` when the address already has a live account, naming
  Google when that is the method it uses.
- A typed address is unverified (`auth_accounts.email_verified = false`), so
  a password account never joins a Google account's profile and vice versa.
  Deleting the account clears the hash; signing up again starts a fresh
  identity. `410` on sign-in means deletion is in progress or finished.
- `AUTH_ALLOWED_GOOGLE_DOMAINS` switches password sign-in off entirely.

### POST /brain/invoke

The only endpoint any surface ever calls.

**Request**

```json
{
  "user_id": "string (UUID, required)",
  "surface": "extension | web_app | recruiter_saas (required)",
  "brain": "candidate | recruiter (required)",
  "request_type": "career_map | mentor_session | job_match | skill_gap | offer_evaluation | resume_tailor | behavioral_profile | retention_predict (required)",
  "payload": "object (required)",
  "session_id": "string (optional)",
  "confidence_required": 0.7,
  "max_latency_ms": 2000,
  "max_cost_usd": 0.05,
  "trace_id": "string (optional — UUID generated if omitted)"
}
```

**Response 200**

```json
{
  "result": "object",
  "confidence": 0.82,
  "explanation": {
    "summary": "string",
    "reasoning": "string",
    "evidence": ["string"],
    "confidence_note": "string | null",
    "mode": "inline | drilldown | audit | disclosure"
  },
  "audit": {
    "verdict": "pass | annotate | downgrade | block",
    "checks": {
      "confidence":      { "passed": true, "score": 0.1 },
      "reasoning_trace": { "passed": true, "score": 0.0 },
      "hallucination":   { "passed": true, "score": 0.05 }
    },
    "overall_risk_score": 0.05,
    "annotations": [{ "field": "string", "note": "string", "severity": "info | warning | critical" }],
    "confidence_adjustment": 0.0,
    "blocked_reason": null,
    "audit_trace_id": "string (UUID)"
  },
  "trace_id": "string (UUID)",
  "agents_invoked": ["planner", "career_forecasting"],
  "memory_reads": 0,
  "memory_writes": 0,
  "tokens_used": { "input": 840, "output": 310, "total": 1150 },
  "cost_usd": 0.0009,
  "latency_ms": 1240,
  "warnings": ["string"],
  "errors": []
}
```

When `audit.verdict` is `annotate` or `downgrade`, `result` will contain a `_warnings` key.

**Response 422 — Auditor blocked**

```json
{
  "detail": {
    "error": "output_blocked",
    "reason": "Failed checks: ['reasoning_trace']. Risk score: 0.50",
    "audit_trace_id": "string"
  }
}
```

### GET /health

```json
{ "status": "ok", "service": "brain_api" }
```

---

## Career DNA Service (`career_dna_service` — port 8001)

Internal service. Not exposed publicly. Called only by `brain_api`.

### GET /health

```json
{ "status": "ok", "service": "career_dna" }
```

### GET /career-dna/{person_id}

Returns full Career DNA profile. 404 if not found or tombstoned.

```json
{
  "person_id": "string",
  "roles": [
    {
      "sequence": 1,
      "title": "Senior Product Manager",
      "employer": "stripe",
      "seniority": "junior | mid | senior | principal | exec",
      "function": "engineering | product | marketing | design | data | general",
      "is_current": true,
      "start_date": "2021-03-01"
    }
  ],
  "skills": [
    {
      "skill_id": "skill:python",
      "name": "Python",
      "proficiency": 0.85,
      "is_primary": true,
      "years": 5.0
    }
  ]
}
```

### POST /career-dna/trajectory

```json
// Request
{
  "current_role": "string",
  "current_seniority": "string (default: mid)",
  "target_role": "string",
  "max_years": 5,
  "limit": 20
}

// Response
{
  "comparable_cases": [...],
  "confidence": "high | medium | low",
  "basis": "exact | structural",
  "total_cases": 47
}
```

Confidence: high ≥5 cases, medium 2–4, low <2.
Layer 2 (vector) active Phase 4. Current fallback: Layer 3 structural CareerStage.

### GET /career-dna/skill-gap?candidate_id=&target_role=

```json
{
  "candidate_id": "string",
  "target_role": "string",
  "gaps": [
    {
      "skill_id": "skill:sql",
      "peers_with_skill": 37,
      "prevalence": 0.74,
      "required_proficiency": 0.72,
      "candidate_proficiency": 0.0,
      "gap_status": "missing | below_required | adequate"
    }
  ]
}
```

Skills in >40% of target-role peers at proficiency ≥0.6. Max 10 results, ranked by prevalence.

### POST /career-dna/ingest/resume

```json
// Request
{ "person_id": "string", "resume_text": "string" }

// Response 200
{
  "status": "ok",
  "person_id": "string",
  "nodes_created": 8,
  "edges_created": 10,
  "work_history_entries": 3,
  "skills_extracted": 12,
  "tokens_used": 1842
}

// Response 422
{ "detail": { "status": "error", "reason": "extraction_parse_failed", "raw": "string" } }
```

Confidence gates: `title_confidence < 0.5` → role skipped. `canonical_confidence < 0.8` → skill skipped.
Education and achievement nodes extracted but not yet written to graph — Phase 2.

### POST /career-dna/events

Write to the immutable event_log table.

```json
{
  "person_id": "string",
  "operation": "node_create | edge_create | property_update | tombstone",
  "target_type": "Person | Role | Skill | Employer | ...",
  "target_id": "string",
  "source": "string (pipeline name)",
  "new_value": "object | null",
  "old_value": "object | null",
  "confidence": "float | null",
  "trace_id": "string | null"
}
```

### POST /career-dna/outcomes

```json
{
  "person_id": "string",
  "outcome_type": "offer_accepted | offer_declined | hired | left_role | promoted",
  "role_id": "string | null",
  "metadata": "object | null"
}
```

### DELETE /career-dna/{person_id}

GDPR tombstone. Overwrites `email`, `name`, `embedding`. Sets `deleted_at`. Structure retained.

```json
{ "status": "tombstoned", "person_id": "string" }
```

---

## Voice Agent Service (`voice_agent_service` — port 8002)

Voice is a **Custom LLM** integration with ElevenLabs: ElevenLabs handles
speech in both directions and calls *this service* as the language model.
Text chat never touches ElevenLabs — the coach page posts text straight to
brain-api `/brain/chat`. The two paths share memory through brain-api.

### POST /voice/session/start

Called by the SaaS backend once the user is authenticated. Requires header
`X-Voice-Session-Secret` matching `VOICE_SESSION_SHARED_SECRET`
(`starity-production/internal`). Body: `{"user_id": "<person_id>"}`.

Returns an opaque short-lived `session_token`, a `session_id`, and a signed
ElevenLabs `connection_url` for the browser. Checks the person's voice-minute
allowance via brain-api `/billing/voice-allowance/{user_id}` first.

Session state lives in ElastiCache Serverless (Valkey), which runs in
**cluster mode**: a Lua script touching two keys in different hash slots is
refused with `CROSSSLOT`. The store therefore uses single-key commands with a
re-read barrier (see `voice_agent_service/session/store.py`).

### GET /voice/session/verify

`Authorization: Bearer <session_token>` → `{"valid": true, "user_id", "session_id"}`,
or 401 `invalid or expired session`.

### POST /voice/session/end

Same secret header. Body `{"user_id", "session_token"}`. Records usage minutes
and invalidates the token.

### POST /v1/chat/completions — the ElevenLabs bridge

OpenAI-compatible endpoint that ElevenLabs is configured to call as its LLM.
Two authentication gates, in order:

| Missing | Response |
|---|---|
| `X-Coach-Secret` ≠ `BRIDGE_SHARED_SECRET` | `401 {"error":"unauthorized"}` |
| no resolvable session and no `X-Person-Id` | `401 {"error":"invalid_session"}` (production only) |

The person is normally identified from `session_token`, which the widget sets
as `customLlmExtraBody` and ElevenLabs forwards inside the request body under
`elevenlabs_extra_body` (the bridge also accepts the older
`custom_llm_extra_body` / `extra_body` / `dynamic_variables` shapes). It is
validated server-side. `X-Person-Id` is a trusted-caller fallback that lets a
static verification probe pass; real calls never need it, and it should be
removed from the agent once the connection test is done, because anyone holding
the bridge secret could otherwise name any person. Client-supplied `career_dna_summary` /
`conversation_context` in the body are **ignored** — the bridge re-fetches the
Career DNA itself from the validated person id.

Responds with SSE (`text/event-stream`, `chat.completion.chunk` objects,
terminated by `data: [DONE]`) when `stream: true`.

**ElevenLabs agent configuration that verifies:**

| Field | Value |
|---|---|
| Server URL | `https://coach.starity.co/api/voice/v1/` (ElevenLabs appends `/chat/completions`) |
| Model ID | any non-empty value; the bridge ignores it |
| Request header | `X-Coach-Secret: <BRIDGE_SHARED_SECRET>` |
| Request header | `X-Person-Id: <any valid person id>` (only while running the dashboard connection test; remove afterwards) |
| Security → overrides | `custom_llm_extra_body` **enabled**, else the socket closes `1008 "Custom LLM extra body override is not allowed for this AI agent"` |

Latency: Brain's grounded reply takes ~7–12 s (brain-api → OpenRouter), which
exceeds ElevenLabs' `cascade_timeout_seconds` (8 s by default, 15 s maximum).
The bridge therefore streams `VOICE_BUFFER_PHRASE` ("Let me think about
that... ") as its first content chunk on every streamed turn, so the provider
hears a token within a second and the caller gets an audible cue not to repeat
themselves. The dashboard connection test waits for the complete reply and may
still report **"LLM cascade error"**; a live widget call is the real test.

---

## Error Codes

| HTTP | Meaning |
|---|---|
| 422 | Auditor blocked (brain_api) or extraction failed / invalid input |
| 404 | Person not found or tombstoned |
| 500 | Internal error — check service logs |
