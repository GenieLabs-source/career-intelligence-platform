# Genie Voice Coach — Embeddable Widget

A framework-agnostic Web Component (`<voice-coach>`) that adds a talk-to-your-coach
mic button to any page. Works in plain HTML, React, Vue, Svelte — anywhere.

## Quick start (dev)

```html
<script type="module" src="/path/to/voice-coach-widget.js"></script>
<voice-coach api-base="http://localhost:8002" user-id="person_123"></voice-coach>
```

Clicking the mic calls `POST {api-base}/voice/session/start`, then—if an ElevenLabs
agent is configured—opens a live voice call via the ElevenLabs browser SDK.
Until then it honestly shows *"Voice isn't configured yet."*

## Production auth (recommended)

Do **not** expose `user-id` in the browser. Instead:

1. Your SaaS backend authenticates the user (its own session/cookie).
2. It exposes a same-origin endpoint (e.g. `POST /api/voice/session`) that calls the
   voice service's `POST /voice/session/start` with the authenticated `user_id`
   and returns the JSON unchanged.
3. It exposes a matching authenticated finalization endpoint (e.g.
   `POST /api/voice/session/end`) that forwards the opaque token to the voice
   service's `POST /voice/session/end`.
4. Point the widget at both routes:

```html
<voice-coach
  token-endpoint="/api/voice/session"
  end-endpoint="/api/voice/session/end">
</voice-coach>
```

The widget refuses to call `token-endpoint` unless an explicit `end-endpoint` is
also configured. Both requests use `credentials: include`, so the browser never
sees a raw user id and the session is scoped server-side to the right Career DNA.

## Attributes

| Attribute | Purpose |
|-----------|---------|
| `api-base` | Voice service base URL (dev/direct mode). |
| `user-id` | person_id for dev/direct mode only. |
| `token-endpoint` | Your backend's session endpoint (production mode; takes precedence). |
| `end-endpoint` | Your backend's authenticated finalization endpoint. Required with `token-endpoint`. |

## Events

The element emits `statechange` with `{ state, message }` where `state` is one of
`idle · connecting · listening · speaking · error`. Use it to sync your own UI.

```js
document.querySelector("voice-coach")
  .addEventListener("statechange", e => console.log(e.detail));
```

## React usage

Web Components work directly in React 19+. For earlier React, render the element and
set attributes via a ref. Load the script once (e.g. in your entry) and use
`<voice-coach token-endpoint="/api/voice/session" end-endpoint="/api/voice/session/end" />`
in JSX.

## Notes

- The ElevenLabs SDK is loaded on demand from a CDN inside the widget, so the only
  provider reference in your frontend is this file — swap it to change providers.
- Requires microphone permission; the browser prompts on first session.
- A network failure during finalization retains the opaque token for retry. If a
  retry receives the voice service's `401 invalid or expired session` response
  after an ambiguous network failure, the widget treats the token as already
  consumed. Other `401` responses remain retryable; `410` is terminal because
  the account was erased.
- See `demo.html` for a working example with a live state log.
