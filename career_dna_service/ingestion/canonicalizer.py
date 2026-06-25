from __future__ import annotations

import json
import os
from difflib import SequenceMatcher

from anthropic import AsyncAnthropic

from .taxonomy import exact_match, all_canonical_ids, SKILL_TAXONOMY

_client = AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

# Thresholds
EXACT_CONFIDENCE = 1.0
FUZZY_THRESHOLD = 0.82        # minimum ratio for fuzzy match
FUZZY_CONFIDENCE = 0.85
LLM_FALLBACK_CONFIDENCE = 0.80  # LLM matches treated as 0.80
REJECT_THRESHOLD = 0.80       # below this → flag for human review


async def canonicalize(raw_skill: str) -> tuple[str | None, float]:
    """
    Map a raw skill string to a canonical_id with confidence.
    Returns (canonical_id, confidence) or (None, score) if below threshold.

    Three layers:
    1. Exact match against name + alias index → confidence 1.0
    2. Fuzzy string match → confidence 0.85 if ratio ≥ 0.82
    3. LLM match against taxonomy → confidence 0.80

    Anything below REJECT_THRESHOLD is returned as (None, score) for human review.
    """
    normalized = raw_skill.strip().lower()

    # Layer 1: exact
    canonical = exact_match(normalized)
    if canonical:
        return canonical, EXACT_CONFIDENCE

    # Layer 2: fuzzy against all alias keys
    best_ratio = 0.0
    best_id = None
    for alias, cid in _build_alias_list():
        ratio = SequenceMatcher(None, normalized, alias).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_id = cid

    if best_ratio >= FUZZY_THRESHOLD and best_id:
        return best_id, FUZZY_CONFIDENCE

    # Layer 3: LLM
    try:
        taxonomy_sample = json.dumps(
            {k: v["name"] for k, v in SKILL_TAXONOMY.items() if isinstance(v, dict)},
            indent=None
        )[:3000]

        msg = await _client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=150,
            messages=[{
                "role": "user",
                "content": (
                    f"Map this raw skill to the closest canonical skill ID from the taxonomy below.\n"
                    f"Raw skill: \"{raw_skill}\"\n\n"
                    f"Taxonomy (id: name):\n{taxonomy_sample}\n\n"
                    f"Respond with JSON only: {{\"canonical_id\": \"skill:xxx\", \"confidence\": 0.0}}\n"
                    f"Set confidence 0.0 if there is no reasonable match.\n"
                    f"Use exactly the canonical_id strings from the taxonomy."
                ),
            }],
        )
        parsed = json.loads(msg.content[0].text.strip())
        cid = parsed.get("canonical_id", "")
        conf = float(parsed.get("confidence", 0.0))

        if cid in SKILL_TAXONOMY and conf >= REJECT_THRESHOLD:
            return cid, min(conf, LLM_FALLBACK_CONFIDENCE)

        return None, conf

    except Exception:
        return None, 0.0


def _build_alias_list() -> list[tuple[str, str]]:
    result = []
    for cid, meta in SKILL_TAXONOMY.items():
        if isinstance(meta, dict):
            result.append((meta["name"].lower(), cid))
            for alias in meta.get("aliases", []):
                result.append((alias.lower(), cid))
    return result


async def canonicalize_batch(raw_skills: list[str]) -> list[tuple[str | None, float]]:
    """Canonicalize a list of skills. Returns list of (canonical_id|None, confidence)."""
    import asyncio
    return await asyncio.gather(*[canonicalize(s) for s in raw_skills])
