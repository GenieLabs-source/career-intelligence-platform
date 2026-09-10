# Voice Coach Integration

The voice service is the audio and session boundary for Starity coaching. Career
reasoning remains in `brain_api`; Career DNA remains authoritative in
`career_dna_service`.

## Architecture

```text
Browser
  -> POST brain_api /voice/session/start
  -> voice_agent_service /voice/session/start
  -> opaque Redis-backed session token + provider connection URL
  -> ElevenLabs browser session
  -> voice_agent_service /v1/chat/completions
  -> brain_api /v1/chat/completions
  -> governed shared ai_gateway
  -> canonical Career DNA narrative
```

The browser never chooses the Career DNA used for coaching. Brain resolves the
person identity and reloads graph-backed context server-side.

The provider-compatible endpoint uses SSE framing, but the governed AI gateway
currently audits the complete model result before emitting it. Treat this as a
buffered streamed response, not token-by-token delivery.

## Providers

`VOICE_PROVIDER=elevenlabs` is the default and the bundled browser transport.
Configure:

```dotenv
VOICE_PROVIDER=elevenlabs
ELEVENLABS_API_KEY=
ELEVENLABS_AGENT_ID=
```

`VOICE_PROVIDER=google` selects the Google Cloud STT/TTS server adapter. It does
not currently return a browser connection URL, so use it only from a
server-managed audio transport:

```dotenv
VOICE_PROVIDER=google
GOOGLE_APPLICATION_CREDENTIALS=/run/secrets/google-application-credentials.json
GOOGLE_PROJECT_ID=
```

For Docker Compose, mount the credential file with a local override rather
than copying it into the image:

```yaml
# compose.google-voice.yml
services:
  voice_agent_service:
    volumes:
      - ${GOOGLE_APPLICATION_CREDENTIALS_HOST_PATH}:/run/secrets/google-application-credentials.json:ro
```

```bash
GOOGLE_APPLICATION_CREDENTIALS_HOST_PATH=/absolute/path/to/service-account.json \
docker compose -f docker-compose.yml -f compose.google-voice.yml up --build
```

The reasoning model is configured with the repository-wide `AI_PROVIDER`,
`AI_BASE_URL`, and `AI_MODEL_*` settings. Voice and coaching calls use the same
cost, latency, audit, and provider-governance path as other Brain AI calls.

## Session Security

1. The authenticated product backend calls Brain
   `POST /voice/session/start` for the verified person.
2. Brain forwards to the voice service with `VOICE_SESSION_SHARED_SECRET`.
3. The voice service mints a random opaque token and stores its person/session
   mapping in Redis with `SESSION_TTL_SECONDS`.
4. The public provider bridge resolves only that token. In production it rejects
   missing or invalid sessions. Staging uses the same fail-closed policy.
5. `BRIDGE_SHARED_SECRET` protects the provider callback endpoint.

The bundled widget forwards `session_token` in the provider's dynamic variables
and custom-LLM body. On stop or disconnect it calls the configured `end-endpoint`
or the default voice `/voice/session/end` endpoint so revocation and accounting
are not left to token expiry. Provider startup failures, provider errors, and
page teardown use the same idempotent finalization path.

Production `token-endpoint` mode requires an explicit authenticated
`end-endpoint`; the widget validates both before requesting a token. A failed
network request retains the token for retry. The voice service's
`401 invalid or expired session` response is treated as already consumed only
after an ambiguous network failure; other authorization failures remain
retryable. `410` is terminal because the account has been erased.

Session verification uses a bearer header so opaque tokens never appear in URLs:

```http
GET /voice/session/verify
Authorization: Bearer <opaque-session-token>
```

Callers migrating from `GET /voice/session/verify?token=...` must move the token
to the `Authorization` header. Query-string tokens are no longer accepted.

Set distinct production secrets:

```dotenv
VOICE_SESSION_SHARED_SECRET=
BRIDGE_SHARED_SECRET=
BRAIN_INTERNAL_SHARED_SECRET=
```

Development can boot without these secrets. Staging and production readiness
fails closed when required identity or bridge configuration is missing.

## Usage Finalization

Ending a call uses `POST /voice/session/end`. The voice service atomically:

- revokes the browser session token;
- persists a Redis finalization record;
- submits server-accounted minutes to Brain using the session id as an
  idempotency key;
- retries delivery until Brain accepts it.

Account deletion removes person-scoped usage, active voice sessions, pending
finalizations, and finalized-session markers from Redis.

## Run

From the repository root:

```bash
cp .env.example .env
docker compose up --build -d
curl -fsS http://localhost:8002/health
```

Endpoints:

- `GET /health`: process health and selected provider.
- `GET /ready`: provider, Redis finalization store, and Brain dependency checks.
- `POST /voice/session/start`: trusted session handoff.
- `POST /voice/session/end`: durable usage finalization.
- `GET /voice/session/verify`: bearer-header session verification.
- `POST /v1/chat/completions`: provider-compatible Brain bridge.

The voice bridge calls Brain's private `POST /v1/chat/completions` route after
resolving the opaque session token. Through the public application proxy the
same Brain route is `/api/brain/v1/chat/completions`. The legacy internal
`/brain/converse/stream` route remains available during migration.

## Scaling

Session and finalization state is shared through Redis, so multiple service
instances can run behind a load balancer. All instances must use the same Redis
database and server-to-server secrets.

## Production Checklist

- Configure provider credentials through a secret manager.
- Configure OIDC on Brain and keep person-scoped APIs behind the authenticated
  central client.
- Set all three shared secrets to different random values.
- Restrict `VOICE_CORS_ALLOWED_ORIGINS` to product origins.
- Put TLS and rate limiting in front of public endpoints.
- Keep Brain and Career DNA URLs on the private service network.
- Configure ElevenLabs Custom LLM extra body to forward `session_token`.

## Validation

The repository tests cover opaque token ownership, revocation, durable
finalization, retry after Brain outage, idempotent minute accounting, provider
selection, canonical Career DNA grounding, and browser session handoff. See the
commands in the root `README.md`.
