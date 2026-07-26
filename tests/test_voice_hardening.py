from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

import voice_agent_service.main as voice_main


ROOT = Path(__file__).resolve().parents[1]
WIDGET = ROOT / "voice_agent_service" / "widget" / "voice-coach-widget.js"
WIDGET_README = ROOT / "voice_agent_service" / "widget" / "README.md"


@pytest.mark.asyncio
async def test_verify_session_accepts_only_bearer_header(monkeypatch):
    resolved_tokens: list[str] = []

    async def resolve(token: str):
        resolved_tokens.append(token)
        return SimpleNamespace(person_id="person-1", session_id="session-1")

    monkeypatch.setattr(voice_main, "resolve_record", resolve)
    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        query_response = await client.get(
            "/voice/session/verify?token=query-token"
        )
        header_response = await client.get(
            "/voice/session/verify",
            headers={"Authorization": "Bearer header-token"},
        )

    assert query_response.status_code == 401
    assert header_response.status_code == 200
    assert header_response.json() == {
        "valid": True,
        "user_id": "person-1",
        "session_id": "session-1",
    }
    assert resolved_tokens == ["header-token"]


@pytest.mark.parametrize(
    "authorization",
    ["", "token", "Basic token", "Bearer", "Bearer ", "Bearer two tokens"],
)
def test_verify_session_rejects_malformed_authorization(authorization):
    with pytest.raises(HTTPException) as error:
        voice_main._bearer_session_token(authorization)

    assert error.value.status_code == 401


def test_verify_openapi_exposes_header_not_query_token():
    operation = voice_main.app.openapi()["paths"]["/voice/session/verify"]["get"]
    parameters = {
        (parameter["name"], parameter["in"])
        for parameter in operation["parameters"]
    }

    assert ("authorization", "header") in parameters
    assert ("token", "query") not in parameters


class _AllowanceResponse:
    status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return {"allowed": True, "remaining": 10}


class _AllowanceClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, *args, **kwargs):
        return _AllowanceResponse()


@pytest.mark.asyncio
async def test_provider_creation_failure_revokes_minted_token_once(monkeypatch):
    revoked: list[str] = []

    class Provider:
        name = "portable-provider"

        async def create_session(self, **kwargs):
            raise RuntimeError("provider unavailable")

    async def mint(*args, **kwargs):
        return "minted-token"

    async def revoke(token):
        revoked.append(token)

    monkeypatch.setattr(voice_main.httpx, "AsyncClient", _AllowanceClient)
    monkeypatch.setattr(voice_main, "mint_session", mint)
    monkeypatch.setattr(voice_main, "revoke", revoke)
    monkeypatch.setattr(voice_main, "get_provider", lambda: Provider())
    monkeypatch.setattr(voice_main.config, "VOICE_SESSION_SHARED_SECRET", "")
    monkeypatch.setattr(voice_main.config, "ENVIRONMENT", "development")

    with pytest.raises(HTTPException) as error:
        await voice_main.start_session(
            voice_main.StartSessionRequest(user_id="person-1")
        )

    assert error.value.status_code == 503
    assert revoked == ["minted-token"]


@pytest.mark.asyncio
async def test_missing_connection_url_revokes_minted_token_once(monkeypatch):
    revoked: list[str] = []

    class Provider:
        name = "portable-provider"

        async def create_session(self, **kwargs):
            return SimpleNamespace(
                provider=self.name,
                connection_url=None,
                connection_token=None,
                metadata={"reason": "transport unavailable"},
            )

    async def mint(*args, **kwargs):
        return "minted-token"

    async def revoke(token):
        revoked.append(token)

    monkeypatch.setattr(voice_main.httpx, "AsyncClient", _AllowanceClient)
    monkeypatch.setattr(voice_main, "mint_session", mint)
    monkeypatch.setattr(voice_main, "revoke", revoke)
    monkeypatch.setattr(voice_main, "get_provider", lambda: Provider())
    monkeypatch.setattr(voice_main.config, "VOICE_SESSION_SHARED_SECRET", "")
    monkeypatch.setattr(voice_main.config, "ENVIRONMENT", "development")

    response = await voice_main.start_session(
        voice_main.StartSessionRequest(user_id="person-1")
    )

    assert response["session_token"] is None
    assert response["connection_url"] is None
    assert revoked == ["minted-token"]


NODE_LIFECYCLE_TEST = r"""
import fs from "node:fs";

globalThis.HTMLElement = class {
  constructor() {
    this._attrs = {};
    this.shadowRoot = {};
  }
  attachShadow() { return this.shadowRoot; }
  getAttribute(name) { return this._attrs[name] || null; }
};
globalThis.CustomEvent = class {
  constructor(name, options) { this.name = name; this.detail = options?.detail; }
};
globalThis.customElements = { define() {} };
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};

const source = fs.readFileSync(process.argv[1], "utf8");
const moduleUrl = "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const { default: VoiceCoach } = await import(moduleUrl);

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

async function assertRejects(operation, message) {
  try {
    await operation();
  } catch (_) {
    return;
  }
  throw new Error(message);
}

async function exercise(name, trigger, setup = {}) {
  let endCalls = 0;
  let providerEnds = 0;
  let callbacks = null;
  let lastRequest = null;
  const widget = new VoiceCoach();
  widget._attrs = {
    "api-base": "https://voice.test",
    "user-id": "person-1",
  };
  widget._setState = (state, message) => {
    widget._state = state;
    widget._message = message;
  };
  widget._startSession = async () => ({
    session_token: "token-" + name,
    connection_url: setup.missingUrl ? null : "wss://provider.test/session",
    provider_note: setup.missingUrl ? "provider unavailable" : null,
  });
  widget._loadConversation = async () => {
    if (setup.importFailure) throw new Error("sdk import failed");
    return {
      Conversation: {
        startSession: async (options) => {
          callbacks = options;
          if (setup.startFailure) throw new Error("provider start failed");
          return {
            endSession: async () => {
              providerEnds += 1;
              if (setup.disconnectOnEnd) options.onDisconnect();
            },
          };
        },
      },
    };
  };
  globalThis.fetch = async (url, options) => {
    endCalls += 1;
    lastRequest = { url, options };
    return { ok: true, status: 200 };
  };

  await widget._start();
  await trigger(widget, callbacks);
  if (widget._terminationPromise) await widget._terminationPromise;

  assert(endCalls === 1, `${name}: expected one finalization, got ${endCalls}`);
  assert(lastRequest.options.keepalive === true, `${name}: missing keepalive`);
  const body = JSON.parse(lastRequest.options.body);
  assert(body.session_token === "token-" + name, `${name}: wrong token`);
  if (setup.expectProviderEnd) {
    assert(providerEnds === 1, `${name}: provider ended ${providerEnds} times`);
  }
}

await exercise("missing-url", async () => {}, { missingUrl: true });
await exercise("sdk-import", async () => {}, { importFailure: true });
await exercise("provider-start", async () => {}, { startFailure: true });
await exercise(
  "provider-error",
  async (widget, callbacks) => {
    callbacks.onError(new Error("provider failed"));
  },
  { expectProviderEnd: true }
);
await exercise(
  "explicit-stop",
  async (widget) => {
    await Promise.all([widget._stop(), widget._stop(), widget._handleDisconnect()]);
  },
  { expectProviderEnd: true, disconnectOnEnd: true }
);
await exercise(
  "provider-disconnect",
  async (widget, callbacks) => {
    callbacks.onDisconnect();
  }
);
await exercise(
  "page-hide",
  async (widget) => {
    widget._pageHideHandler();
  }
);
await exercise(
  "element-disconnect",
  async (widget) => {
    widget.disconnectedCallback();
  },
  { expectProviderEnd: true }
);

{
  let mintCalls = 0;
  const widget = new VoiceCoach();
  widget._attrs = { "token-endpoint": "/api/voice/session" };
  widget._setState = (state, message) => {
    widget._state = state;
    widget._message = message;
  };
  widget._startSession = async () => {
    mintCalls += 1;
    throw new Error("must not be called");
  };

  await widget._start();

  assert(mintCalls === 0, "token endpoint called without an end endpoint");
  assert(widget._state === "error", "missing end endpoint must show an error");
  assert(
    widget._message.includes("end-endpoint is required"),
    "missing end endpoint error is not actionable"
  );
}

{
  let fetchCalls = 0;
  const widget = new VoiceCoach();
  widget._attrs = { "token-endpoint": "/api/voice/session" };
  globalThis.fetch = async () => {
    fetchCalls += 1;
    return { ok: true, json: async () => ({}) };
  };

  await assertRejects(
    () => widget._startSession(),
    "programmatic token request should require an end endpoint"
  );
  assert(fetchCalls === 0, "programmatic token request bypassed validation");
}

{
  let calls = 0;
  const widget = new VoiceCoach();
  widget._attrs = {
    "api-base": "https://voice.test",
    "user-id": "person-1",
  };
  widget._sessionToken = "response-lost-token";
  globalThis.fetch = async () => {
    calls += 1;
    if (calls === 1) throw new TypeError("network response lost");
    return {
      ok: false,
      status: 401,
      json: async () => ({ detail: "invalid or expired session" }),
    };
  };

  await assertRejects(
    () => widget._finalizeSession(),
    "network failure should reject"
  );
  assert(
    widget._sessionToken === "response-lost-token",
    "network failure discarded the token"
  );
  assert(
    widget._finalizationPromise === null,
    "network failure retained a rejected promise"
  );

  await widget._finalizeSession();
  assert(calls === 2, "network failure was not retryable");
  assert(widget._sessionToken === null, "idempotent retry was not terminal");
}

{
  let calls = 0;
  const widget = new VoiceCoach();
  widget._attrs = {
    "api-base": "https://voice.test",
    "user-id": "person-1",
  };
  widget._sessionToken = "unauthorized-token";
  globalThis.fetch = async () => {
    calls += 1;
    if (calls === 1) {
      return {
        ok: false,
        status: 401,
        json: async () => ({ detail: "Not authenticated" }),
      };
    }
    return { ok: true, status: 200 };
  };

  await assertRejects(
    () => widget._finalizeSession(),
    "first-response authorization failure should reject"
  );
  assert(
    widget._sessionToken === "unauthorized-token",
    "first-response authorization failure discarded the token"
  );
  await widget._finalizeSession();
  assert(calls === 2, "authorization failure was not retryable");
  assert(widget._sessionToken === null, "successful retry retained the token");
}

{
  const widget = new VoiceCoach();
  widget._attrs = {
    "api-base": "https://voice.test",
    "user-id": "person-1",
  };
  widget._sessionToken = "erased-token";
  globalThis.fetch = async () => ({ ok: false, status: 410 });

  await widget._finalizeSession();
  assert(widget._sessionToken === null, "410 must terminate finalization");
}
"""


def test_widget_lifecycle_and_production_endpoint_contracts():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the widget lifecycle contract test")

    result = subprocess.run(
        [node, "--input-type=module", "-e", NODE_LIFECYCLE_TEST, str(WIDGET)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr or result.stdout


def test_widget_readme_configures_both_production_endpoints():
    documentation = WIDGET_README.read_text(encoding="utf-8")

    assert 'token-endpoint="/api/voice/session"' in documentation
    assert 'end-endpoint="/api/voice/session/end"' in documentation
    assert "Required with `token-endpoint`" in documentation
