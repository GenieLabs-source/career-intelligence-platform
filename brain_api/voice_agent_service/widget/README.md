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
3. Point the widget at it:

```html
<voice-coach token-endpoint="/api/voice/session"></voice-coach>
```

The widget POSTs to `token-endpoint` with `credentials: include`, so the browser
never sees a raw user id and the session is scoped server-side to the right
Career DNA.

## Attributes

| Attribute | Purpose |
|-----------|---------|
| `api-base` | Voice service base URL (dev/direct mode). |
| `user-id` | person_id for dev/direct mode only. |
| `token-endpoint` | Your backend's session endpoint (production mode; takes precedence). |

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
`<voice-coach token-endpoint="/api/voice/session" />` in JSX.

## Notes

- The ElevenLabs SDK is loaded on demand from a CDN inside the widget, so the only
  provider reference in your frontend is this file — swap it to change providers.
- Requires microphone permission; the browser prompts on first session.
- See `demo.html` for a working example with a live state log.
