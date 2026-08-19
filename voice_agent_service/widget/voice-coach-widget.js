/*
 * Genie Voice Coach — embeddable widget (framework-agnostic Web Component)
 * ---------------------------------------------------------------------------
 * Drop-in for the Job Genie SaaS. Works in plain HTML, React, Vue, etc.
 *
 *   <script type="module" src="/voice/widget/voice-coach-widget.js"></script>
 *   <voice-coach api-base="http://localhost:8002" user-id="person_123"></voice-coach>
 *
 * PRODUCTION AUTH (recommended): instead of exposing user-id in the browser,
 * have your SaaS backend authenticate the user and call
 *   POST {api-base}/voice/session/start
 * then pass the returned session to the widget via the `token-endpoint`
 * attribute (a same-origin URL on YOUR backend that returns the same JSON).
 * The widget will POST to that endpoint (with cookies) instead of hitting the
 * voice service directly with a user-id.
 *
 * The widget delegates the live voice loop to the ElevenLabs browser SDK
 * (@elevenlabs/client), loaded on demand. No provider name is hard-wired into
 * your app — only into this surface widget and the server-side adapter.
 */

const EL_SDK_URL = "https://cdn.jsdelivr.net/npm/@elevenlabs/client@latest/+esm";

const STYLES = `
  :host { all: initial; font-family: system-ui, -apple-system, sans-serif; }
  .wrap { position: fixed; bottom: 24px; right: 24px; z-index: 2147483000;
          display: flex; align-items: center; gap: 12px; }
  .status { background: #16213e; color: #e6e9f0; padding: 8px 14px; border-radius: 999px;
            font-size: 13px; box-shadow: 0 4px 20px rgba(0,0,0,.25); max-width: 240px;
            opacity: 0; transform: translateX(8px); transition: .2s; pointer-events: none; }
  .status.show { opacity: 1; transform: none; }
  .btn { width: 60px; height: 60px; border-radius: 50%; border: none; cursor: pointer;
         background: #f5a623; color: #1a1a2e; display: grid; place-items: center;
         box-shadow: 0 6px 24px rgba(245,166,35,.45); transition: transform .15s, background .2s; }
  .btn:hover { transform: scale(1.06); }
  .btn:disabled { background: #6b7280; cursor: not-allowed; box-shadow: none; }
  .btn.live { background: #e94560; color: #fff; animation: pulse 1.4s infinite; }
  .btn.speaking { background: #1b9e6f; color: #fff; }
  @keyframes pulse { 0%,100% { box-shadow: 0 0 0 0 rgba(233,69,96,.5); }
                     50% { box-shadow: 0 0 0 14px rgba(233,69,96,0); } }
  svg { width: 26px; height: 26px; }
`;

const MIC_ICON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
  stroke-linecap="round" stroke-linejoin="round"><path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/>
  <path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="23"/></svg>`;

const STOP_ICON = `<svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>`;

class VoiceCoach extends HTMLElement {
  constructor() {
    super();
    this._conversation = null;
    this._state = "idle"; // idle | connecting | listening | speaking | error
    this.attachShadow({ mode: "open" });
  }

  connectedCallback() {
    this.shadowRoot.innerHTML = `
      <style>${STYLES}</style>
      <div class="wrap">
        <div class="status" id="status"></div>
        <button class="btn" id="btn" aria-label="Talk to your coach">${MIC_ICON}</button>
      </div>`;
    this._btn = this.shadowRoot.getElementById("btn");
    this._statusEl = this.shadowRoot.getElementById("status");
    this._btn.addEventListener("click", () => this._toggle());
  }

  get apiBase() { return (this.getAttribute("api-base") || "").replace(/\/$/, ""); }
  get userId() { return this.getAttribute("user-id") || ""; }
  get tokenEndpoint() { return this.getAttribute("token-endpoint") || ""; }

  _setState(state, message) {
    this._state = state;
    this._btn.classList.toggle("live", state === "listening");
    this._btn.classList.toggle("speaking", state === "speaking");
    this._btn.innerHTML = state === "idle" || state === "error" ? MIC_ICON : STOP_ICON;
    this._btn.disabled = state === "connecting";
    if (message) {
      this._statusEl.textContent = message;
      this._statusEl.classList.add("show");
    } else {
      this._statusEl.classList.remove("show");
    }
    this.dispatchEvent(new CustomEvent("statechange", { detail: { state, message } }));
  }

  async _toggle() {
    if (this._state === "idle" || this._state === "error") return this._start();
    return this._stop();
  }

  async _startSession() {
    // Prefer the SaaS backend endpoint (cookie-authenticated). Fall back to
    // calling the voice service directly with user-id (dev only).
    if (this.tokenEndpoint) {
      const r = await fetch(this.tokenEndpoint, { method: "POST", credentials: "include" });
      if (!r.ok) throw new Error(`token endpoint ${r.status}`);
      return r.json();
    }
    const r = await fetch(`${this.apiBase}/voice/session/start`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ user_id: this.userId }),
    });
    if (!r.ok) throw new Error(`session start ${r.status}`);
    return r.json();
  }

  async _start() {
    try {
      this._setState("connecting", "Connecting…");
      const session = await this._startSession();

      if (!session.connection_url) {
        // Provider not wired yet — be honest instead of pretending to listen.
        this._setState("error", session.provider_note
          ? `Voice not configured: ${session.provider_note}`
          : "Voice isn't configured yet.");
        return;
      }

      const { Conversation } = await import(EL_SDK_URL);
      this._conversation = await Conversation.startSession({
        signedUrl: session.connection_url,
        onModeChange: ({ mode }) =>
          this._setState(mode === "speaking" ? "speaking" : "listening",
            mode === "speaking" ? "Coach is speaking…" : "Listening…"),
        onError: (err) => this._setState("error", `Error: ${err?.message || err}`),
        onDisconnect: () => this._setState("idle", null),
      });
      this._setState("listening", "Listening…");
    } catch (err) {
      this._setState("error", `Couldn't start: ${err.message || err}`);
    }
  }

  async _stop() {
    try { await this._conversation?.endSession(); } catch (_) {}
    this._conversation = null;
    this._setState("idle", null);
  }

  disconnectedCallback() { this._stop(); }
}

customElements.define("voice-coach", VoiceCoach);
export default VoiceCoach;
