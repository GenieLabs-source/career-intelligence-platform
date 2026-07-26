from __future__ import annotations

from typing import AsyncIterator


async def _governed_generate(**kwargs):
    # Imported lazily to avoid a module cycle while still routing every coach
    # generation through Brain's existing cost, latency, validation, and audit path.
    from .main import _audited_gateway_generate

    return await _audited_gateway_generate(**kwargs)


class _Messages:
    """Compatibility facade backed by the project's provider-neutral gateway."""

    async def create(self, *, model: str, system: str = "", messages: list,
                     max_tokens: int = 1024, **kwargs):
        person_id = str(kwargs.pop("person_id", "") or "").strip()
        request_type = str(kwargs.pop("request_type", "") or "").strip()
        if not person_id or not request_type:
            raise ValueError("person_id and request_type are required for governed AI calls")
        call = await _governed_generate(
            task=kwargs.pop("task", "reasoning"),
            request_type=request_type,
            person_id=person_id,
            model=model,
            system=system,
            messages=messages,
            max_tokens=max_tokens,
            temperature=kwargs.pop("temperature", None),
        )
        return _Response(call["response"].text)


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


async def stream_chat(
    *,
    model: str,
    system: str,
    messages: list,
    person_id: str,
    request_type: str,
    max_tokens: int = 300,
) -> AsyncIterator[str]:
    call = await _governed_generate(
        task="reasoning",
        request_type=request_type,
        person_id=person_id,
        model=model,
        system=system,
        messages=messages,
        max_tokens=max_tokens,
    )
    response = call["response"]
    if response.text:
        yield response.text
