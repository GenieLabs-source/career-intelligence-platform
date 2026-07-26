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
 * attribute and expose a matching authenticated `end-endpoint`. The widget
 * sends the opaque session token to both endpoints with same-origin cookies.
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
    this._sessionToken = null;
    this._finalizationPromise = null;
    this._finalizationWasAmbiguous = false;
    this._terminationPromise = null;
    this._state = "idle"; // idle | connecting | listening | speaking | error
    this._pageHideHandler = () => {
      void this._terminate({ endProvider: false, state: "idle", message: null });
    };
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
    globalThis.addEventListener?.("pagehide", this._pageHideHandler);
  }

  get apiBase() { return (this.getAttribute("api-base") || "").replace(/\/$/, ""); }
  get userId() { return this.getAttribute("user-id") || ""; }
  get tokenEndpoint() { return this.getAttribute("token-endpoint") || ""; }
  get endEndpoint() {
    const configuredEndpoint = this.getAttribute("end-endpoint") || "";
    if (this.tokenEndpoint) return configuredEndpoint;
    return configuredEndpoint
      || (this.apiBase ? `${this.apiBase}/voice/session/end` : "");
  }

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
    this._validateEndpointConfiguration();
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

  _validateEndpointConfiguration() {
    if (this.tokenEndpoint && !this.endEndpoint) {
      throw new Error(
        "end-endpoint is required when token-endpoint is configured"
      );
    }
  }

  async _start() {
    try {
      if (this._terminationPromise) {
        try { await this._terminationPromise; } catch (_) {}
      }
      this._terminationPromise = null;
      if (this._sessionToken) {
        this._setState("connecting", "Finishing previous session…");
        try {
          await this._finalizeSession();
          this._setState("idle", null);
        } catch (err) {
          this._setState(
            "error",
            `Couldn't finish the previous session: ${err.message || err}`
          );
        }
        return;
      }
      this._validateEndpointConfiguration();
      this._setState("connecting", "Connecting…");
      const session = await this._startSession();
      this._sessionToken = session.session_token || null;
      this._finalizationWasAmbiguous = false;

      if (!session.connection_url) {
        // Provider not wired yet — be honest instead of pretending to listen.
        return this._terminate({
          endProvider: false,
          state: "error",
          message: session.provider_note
            ? `Voice not configured: ${session.provider_note}`
            : "Voice isn't configured yet.",
        });
      }

      const { Conversation } = await this._loadConversation();
      const conversation = await Conversation.startSession({
        signedUrl: session.connection_url,
        dynamicVariables: { session_token: session.session_token },
        customLlmExtraBody: { session_token: session.session_token },
        onModeChange: ({ mode }) =>
          this._setState(mode === "speaking" ? "speaking" : "listening",
            mode === "speaking" ? "Coach is speaking…" : "Listening…"),
        onError: (err) => {
          void this._terminate({
            endProvider: true,
            state: "error",
            message: `Error: ${err?.message || err}`,
          });
        },
        onDisconnect: () => { void this._handleDisconnect(); },
      });
      if (this._terminationPromise) {
        try { await conversation.endSession(); } catch (_) {}
        return this._terminationPromise;
      }
      this._conversation = conversation;
      this._setState("listening", "Listening…");
    } catch (err) {
      await this._terminate({
        endProvider: true,
        state: "error",
        message: `Couldn't start: ${err.message || err}`,
      });
    }
  }

  async _loadConversation() {
    return import(EL_SDK_URL);
  }

  async _finalizeSession() {
    if (this._finalizationPromise) return this._finalizationPromise;

    const sessionToken = this._sessionToken;
    if (!sessionToken || !this.endEndpoint) return;
    const body = { session_token: sessionToken };
    if (this.userId) body.user_id = this.userId;
    const finalization = (async () => {
      let response;
      try {
        response = await fetch(this.endEndpoint, {
          method: "POST",
          credentials: "include",
          keepalive: true,
          headers: { "content-type": "application/json" },
          body: JSON.stringify(body),
        });
      } catch (err) {
        // The server may have committed before the response was lost. Preserve
        // the token and let a later attempt resolve that ambiguity.
        this._finalizationWasAmbiguous = true;
        throw err;
      }

      let alreadyFinalized = false;
      if (response.status === 401 && this._finalizationWasAmbiguous) {
        try {
          const payload = await response.json();
          alreadyFinalized = payload?.detail === "invalid or expired session";
        } catch (_) {}
      }
      const terminal = response.ok || response.status === 410 || alreadyFinalized;
      if (!terminal) throw new Error(`session end ${response.status}`);

      if (this._sessionToken === sessionToken) {
        this._sessionToken = null;
      }
      this._finalizationWasAmbiguous = false;
    })();
    this._finalizationPromise = finalization;
    try {
      return await finalization;
    } finally {
      if (this._finalizationPromise === finalization) {
        this._finalizationPromise = null;
      }
    }
  }

  async _handleDisconnect() {
    return this._terminate({ endProvider: false, state: "idle", message: null });
  }

  _terminate({ endProvider, state, message }) {
    if (this._terminationPromise) return this._terminationPromise;
    let settleTermination;
    this._terminationPromise = new Promise((resolve) => {
      settleTermination = resolve;
    });
    void (async () => {
      try {
        const conversation = this._conversation;
        this._conversation = null;
        if (endProvider) {
          try { await conversation?.endSession(); } catch (_) {}
        }
        try {
          await this._finalizeSession();
          this._setState(state, message);
        } catch (err) {
          this._setState(
            "error",
            `Session cleanup pending: ${err.message || err}`
          );
        }
      } finally {
        this._terminationPromise = null;
        settleTermination();
      }
    })();
    return this._terminationPromise;
  }

  async _stop() {
    return this._terminate({ endProvider: true, state: "idle", message: null });
  }

  disconnectedCallback() {
    globalThis.removeEventListener?.("pagehide", this._pageHideHandler);
    void this._stop();
  }
}

customElements.define("voice-coach", VoiceCoach);
export default VoiceCoach;
