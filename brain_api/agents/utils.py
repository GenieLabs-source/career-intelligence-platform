from __future__ import annotations

import re
from typing import Any

from ai_gateway import ProviderResponseError, extract_json


def strip_json_fences(text: str) -> str:
    """
    Remove markdown code fences from LLM JSON output.
    Handles: ```json, ```JSON, ```, ```\n, and nested content.
    """
    raw = text.strip()
    # Match opening fence: ```json or ``` followed by optional text + newline
    raw = re.sub(r'^```[a-zA-Z]*\n?', '', raw)
    # Match closing fence at end
    raw = re.sub(r'\n?```\s*$', '', raw)
    return raw.strip()


def parse_json_object(text: str) -> dict[str, Any]:
    """Parse a provider response and require the object shape agents expect."""
    try:
        parsed = extract_json(text)
    except ProviderResponseError as exc:
        raise ValueError("Provider response did not contain valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Provider response must be a JSON object")
    return parsed
