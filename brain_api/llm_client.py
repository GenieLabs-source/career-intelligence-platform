from __future__ import annotations

import os
from typing import AsyncIterator

import httpx

_API_KEY = os.environ.get("AI_API_KEY") or os.environ.get("OPENROUTER_API_KEY", "")
_BASE_URL = os.environ.get("AI_BASE_URL", "https://openrouter.ai/api/v1")


class _Messages:
    """Minimal Anthropic-compatible messages interface backed by OpenRouter."""

    async def create(self, *, model: str, system: str = "", messages: list,
                     max_tokens: int = 1024, **kwargs):
        headers = {"Authorization": f"Bearer {_API_KEY}", "Content-Type": "application/json"}
        oai_messages = []
        if system:
            oai_messages.append({"role": "system", "content": system})
        for m in messages:
            oai_messages.append({"role": m["role"], "content": m["content"]})
        body = {"model": model, "messages": oai_messages, "max_tokens": max_tokens}
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(f"{_BASE_URL}/chat/completions", headers=headers, json=body)
            resp.raise_for_status()
            data = resp.json()
        text = data["choices"][0]["message"]["content"]
        return _Response(text)


class _ContentBlock:
    def __init__(self, text: str):
        self.type = "text"
        self.text = text


class _Response:
    def __init__(self, text: str):
        self.content = [_ContentBlock(text)]


class _Client:
    def __init__(self):
        self.messages = _Messages()


def get_llm_client():
    return _Client()


async def stream_chat(*, model: str, system: str, messages: list,
                      max_tokens: int = 300) -> AsyncIterator[str]:
    headers = {"Authorization": f"Bearer {_API_KEY}", "Content-Type": "application/json"}
    oai_messages = []
    if system:
        oai_messages.append({"role": "system", "content": system})
    for m in messages:
        oai_messages.append({"role": m["role"], "content": m["content"]})
    body = {"model": model, "messages": oai_messages, "max_tokens": max_tokens, "stream": True}
    async with httpx.AsyncClient(timeout=60) as client:
        async with client.stream("POST", f"{_BASE_URL}/chat/completions",
                                  headers=headers, json=body) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                payload = line[6:]
                if payload.strip() == "[DONE]":
                    break
                import json
                try:
                    chunk = json.loads(payload)
                    delta = chunk["choices"][0].get("delta", {}).get("content", "")
                    if delta:
                        yield delta
                except (json.JSONDecodeError, KeyError, IndexError):
                    continue
