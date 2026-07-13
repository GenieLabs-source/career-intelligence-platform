from __future__ import annotations
import re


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
