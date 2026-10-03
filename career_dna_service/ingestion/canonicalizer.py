from __future__ import annotations

import asyncio
import json
import math
from difflib import SequenceMatcher
from typing import Any, Optional

from ai_gateway import ProviderResponseError, gateway

from .taxonomy import exact_match, SKILL_TAXONOMY

# Thresholds
EXACT_CONFIDENCE = 1.0
FUZZY_THRESHOLD = 0.82        # minimum ratio for fuzzy match
FUZZY_CONFIDENCE = 0.85
LLM_FALLBACK_CONFIDENCE = 0.80  # LLM matches treated as 0.80
REJECT_THRESHOLD = 0.80       # below this → flag for human review
CANONICALIZATION_MAX_CONCURRENCY = 4

# The whole taxonomy, as the model sees it. It used to be cut at 3,000
# characters, mid-entry: twelve of the 101 skills could never be matched by
# the model, and it was shown a fragment of JSON. The full map is 3.5k
# characters and never changes while the process runs, so it is built once.
_TAXONOMY_PROMPT = json.dumps(
    {k: v["name"] for k, v in SKILL_TAXONOMY.items() if isinstance(v, dict)},
    indent=None,
)

CanonicalizationResult = tuple[Optional[str], float]


class CanonicalizationBatch(list[CanonicalizationResult]):
    """List-compatible canonicalization results with aggregate provider usage."""

    def __init__(
        self,
        results: list[CanonicalizationResult],
        ai_usage: dict[str, Any],
    ) -> None:
        super().__init__(results)
        self.ai_usage = ai_usage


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
    result, _, _ = await _canonicalize_with_usage(raw_skill)
    return result


async def _canonicalize_with_usage(
    raw_skill: str,
) -> tuple[CanonicalizationResult, dict[str, Any] | None, str]:
    if not isinstance(raw_skill, str):
        return (None, 0.0), None, "invalid_input"
    normalized = raw_skill.strip().lower()

    # Layer 1: exact
    canonical = exact_match(normalized)
    if canonical:
        return (canonical, EXACT_CONFIDENCE), None, "exact"

    # Layer 2: fuzzy against all alias keys
    best_ratio = 0.0
    best_id = None
    for alias, cid in _build_alias_list():
        ratio = SequenceMatcher(None, normalized, alias).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_id = cid

    if best_ratio >= FUZZY_THRESHOLD and best_id:
        return (best_id, FUZZY_CONFIDENCE), None, "fuzzy"

    # Layer 3: LLM
    response = None
    try:
        parsed, response = await gateway.generate_json(
            task="extraction",
            # 150 tokens is the answer, not room to think: a reasoning
            # model spent it thinking and every skill fell to layer 4.
            reasoning=False,
            max_tokens=150,
            # Same skill, same taxonomy, same answer - two ingests of one
            # resume must not disagree about what "Spring Boot" maps to.
            temperature=0.0,
            user=(
                f"Map this raw skill to the closest canonical skill ID from the taxonomy below.\n"
                f"Raw skill: \"{raw_skill}\"\n\n"
                f"Taxonomy (id: name):\n{_TAXONOMY_PROMPT}\n\n"
                f"Respond with JSON only: {{\"canonical_id\": \"skill:xxx\", \"confidence\": 0.0}}\n"
                f"Set confidence 0.0 if there is no reasonable match.\n"
                f"Use exactly the canonical_id strings from the taxonomy."
            ),
        )
        if not isinstance(parsed, dict):
            raise ValueError("Canonicalization response must be a JSON object")
        cid = parsed.get("canonical_id", "")
        conf = parsed.get("confidence", 0.0)
        if not isinstance(cid, str) or isinstance(conf, bool) or not isinstance(
            conf, (int, float)
        ):
            outcome = "llm_invalid_contract"
            return (
                (None, 0.0),
                _response_usage(response, outcome=outcome),
                outcome,
            )
        conf = float(conf)
        if not math.isfinite(conf) or not 0.0 <= conf <= 1.0:
            outcome = "llm_invalid_confidence"
            return (
                (None, 0.0),
                _response_usage(response, outcome=outcome),
                outcome,
            )

        if cid in SKILL_TAXONOMY and conf >= REJECT_THRESHOLD:
            outcome = "llm_match"
            return (
                (cid, min(conf, LLM_FALLBACK_CONFIDENCE)),
                _response_usage(response, outcome=outcome),
                outcome,
            )

        outcome = "llm_rejected"
        return (
            (None, conf),
            _response_usage(response, outcome=outcome),
            outcome,
        )

    except ProviderResponseError as exc:
        response = exc.response
        outcome = "llm_parse_failed" if response is not None else "llm_provider_failed"
        usage = (
            _response_usage(response, outcome=outcome)
            if response is not None
            else None
        )
        return (None, 0.0), usage, outcome
    except Exception:
        outcome = "llm_invalid_response" if response is not None else "llm_provider_failed"
        usage = (
            _response_usage(response, outcome=outcome)
            if response is not None
            else None
        )
        return (None, 0.0), usage, outcome


def _build_alias_list() -> list[tuple[str, str]]:
    result = []
    for cid, meta in SKILL_TAXONOMY.items():
        if isinstance(meta, dict):
            result.append((meta["name"].lower(), cid))
            for alias in meta.get("aliases", []):
                result.append((alias.lower(), cid))
    return result


async def canonicalize_batch(raw_skills: list[str]) -> CanonicalizationBatch:
    """Canonicalize skills with bounded concurrency and attached provider usage."""
    semaphore = asyncio.Semaphore(CANONICALIZATION_MAX_CONCURRENCY)

    async def _bounded(raw_skill: str):
        async with semaphore:
            return await _canonicalize_with_usage(raw_skill)

    outcomes = await asyncio.gather(*(_bounded(skill) for skill in raw_skills))
    results: list[CanonicalizationResult] = []
    response_records: list[dict[str, Any]] = []
    outcome_counts: dict[str, int] = {}

    for index, (result, response_usage, outcome) in enumerate(outcomes):
        results.append(result)
        outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1
        if response_usage is not None:
            response_records.append({"skill_index": index, **response_usage})

    return CanonicalizationBatch(
        results,
        _summarize_usage(response_records, outcome_counts),
    )


def _response_usage(response: Any, *, outcome: str) -> dict[str, Any]:
    metadata = response.metadata or {}
    return {
        "outcome": outcome,
        "provider": response.provider,
        "model": response.model,
        "input_tokens": response.input_tokens,
        "output_tokens": response.output_tokens,
        "total_tokens": response.total_tokens,
        "estimated_cost_usd": float(metadata.get("estimated_cost_usd") or 0.0),
        "usage_source": metadata.get("usage_source", "provider"),
        "usage_estimated": bool(metadata.get("usage_estimated", False)),
    }


def _summarize_usage(
    response_records: list[dict[str, Any]],
    outcome_counts: dict[str, int],
) -> dict[str, Any]:
    return {
        "included": bool(response_records),
        "calls": len(response_records),
        "providers": sorted({str(record["provider"]) for record in response_records}),
        "models": sorted({str(record["model"]) for record in response_records}),
        "input_tokens": sum(int(record["input_tokens"]) for record in response_records),
        "output_tokens": sum(int(record["output_tokens"]) for record in response_records),
        "total_tokens": sum(int(record["total_tokens"]) for record in response_records),
        "estimated_cost_usd": round(
            sum(float(record["estimated_cost_usd"]) for record in response_records),
            10,
        ),
        "usage_estimated": any(
            bool(record["usage_estimated"]) for record in response_records
        ),
        "outcomes": outcome_counts,
        "responses": response_records,
    }
