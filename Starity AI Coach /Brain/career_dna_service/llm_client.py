from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

# ── Provider selection ────────────────────────────────────────────────────────
# LLM_PROVIDER=anthropic (default) → unchanged behavior.
# LLM_PROVIDER=openrouter          → route all (non-tool) calls through OpenRouter.
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "anthropic").lower()
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_BASE_URL = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")


def _or_model(anthropic_model: str) -> str:
    """
    Map the canonical Anthropic model ids used across the codebase to OpenRouter
    slugs. Override any of these via env — verify exact slugs at openrouter.ai/models.
    """
    mapping = {
        "claude-opus-4-8":            os.environ.get("OPENROUTER_MODEL_FRONTIER",  "anthropic/claude-opus-4.8"),
        "claude-sonnet-4-6":          os.environ.get("OPENROUTER_MODEL_REASONING", "anthropic/claude-sonnet-4.6"),
        "claude-haiku-4-5-20251001":  os.environ.get("OPENROUTER_MODEL_TRIAGE",    "anthropic/claude-haiku-4.5"),
    }
    return mapping.get(anthropic_model, anthropic_model)


# ── Anthropic-shaped response objects (so call sites need no changes) ──────────
@dataclass
class _Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class _Block:
    text: str
    type: str = "text"


@dataclass
class _Message:
    content: list
    usage: _Usage


def _to_openai_messages(messages: list, system: str | None) -> list:
    out = []
    if system:
        out.append({"role": "system", "content": system})
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):  # anthropic content-parts → flatten to text
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        out.append({"role": m.get("role", "user"), "content": content})
    return out


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        # OpenRouter attribution headers (optional but recommended).
        "HTTP-Referer": os.environ.get("OPENROUTER_REFERRER", "https://jobgenie.ai"),
        "X-Title": "Job Genie",
    }


def _parse(data: dict) -> _Message:
    choice = (data.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    usage = data.get("usage") or {}
    return _Message(
        content=[_Block(text=text)],
        usage=_Usage(
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
        ),
    )


_TOOLS_UNSUPPORTED = (
    "OpenRouter shim does not translate Anthropic tool-calling. Keep tool-using "
    "agents (e.g. research) on Anthropic (LLM_PROVIDER=anthropic), or extend the shim."
)


# ── Async / sync OpenRouter clients that mimic anthropic.*.messages.create ─────
class _AsyncMessages:
    async def create(self, *, model, max_tokens, messages, system=None, tools=None, **_):
        if tools:
            raise NotImplementedError(_TOOLS_UNSUPPORTED)
        async with httpx.AsyncClient(timeout=120) as client:
            r = await client.post(
                f"{OPENROUTER_BASE_URL}/chat/completions",
                headers=_headers(),
                json={"model": _or_model(model), "max_tokens": max_tokens,
                      "messages": _to_openai_messages(messages, system)},
            )
            r.raise_for_status()
            return _parse(r.json())


class _SyncMessages:
    def create(self, *, model, max_tokens, messages, system=None, tools=None, **_):
        if tools:
            raise NotImplementedError(_TOOLS_UNSUPPORTED)
        with httpx.Client(timeout=120) as client:
            r = client.post(
                f"{OPENROUTER_BASE_URL}/chat/completions",
                headers=_headers(),
                json={"model": _or_model(model), "max_tokens": max_tokens,
                      "messages": _to_openai_messages(messages, system)},
            )
            r.raise_for_status()
            return _parse(r.json())


class _AsyncClient:
    def __init__(self):
        self.messages = _AsyncMessages()


class _SyncClient:
    def __init__(self):
        self.messages = _SyncMessages()


def get_llm_client():
    """Async LLM client. Anthropic by default; OpenRouter when LLM_PROVIDER=openrouter."""
    if LLM_PROVIDER == "openrouter":
        return _AsyncClient()
    from anthropic import AsyncAnthropic
    return AsyncAnthropic(api_key=ANTHROPIC_API_KEY)


def get_sync_llm_client():
    """Sync LLM client (used by the recruiter brain in main.py)."""
    if LLM_PROVIDER == "openrouter":
        return _SyncClient()
    from anthropic import Anthropic
    return Anthropic(api_key=ANTHROPIC_API_KEY)
