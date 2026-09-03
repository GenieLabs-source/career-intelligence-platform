from __future__ import annotations

import asyncio
import os
from pathlib import Path
import statistics
import sys

import pytest


if os.environ.get("RUN_PAID_AI_QUALITY_TESTS") != "1":
    pytest.skip(
        "Set RUN_PAID_AI_QUALITY_TESTS=1 to run real-provider quality gates",
        allow_module_level=True,
    )
if sys.version_info < (3, 10):
    pytest.skip("Real Brain quality gates require Python 3.10+", allow_module_level=True)

from ai_gateway import gateway
from brain_api.agents.job_match_11d import SYSTEM, _build_prompt, _score_dimensions


ROOT = Path(__file__).resolve().parents[1]


async def _score_resume(resume_name: str) -> tuple[int, float]:
    resume_text = (ROOT / "test-resumes" / resume_name).read_text(encoding="utf-8")
    parsed, response = await gateway.generate_json(
        task="matching",
        max_tokens=4096,
        system=SYSTEM,
        user=_build_prompt({
            "job_title": "Senior Backend Platform Engineer",
            "company": "Quality Gate Company",
            "job_description": (
                "Build and operate Python and FastAPI platform services, own distributed "
                "systems reliability, and lead backend architecture."
            ),
            "career_dna_summary": resume_text,
        }),
    )
    dimensions = parsed.get("dimensions") or {}
    assert len(dimensions) == 11
    normalized = _score_dimensions(dimensions)
    assert normalized["evidence_coverage"]["supported_dimensions"], normalized
    return int(normalized["overall_score"]), float(
        response.metadata.get("estimated_cost_usd", 0.0)
    )


def test_real_model_orders_aligned_resume_above_unrelated_resume_consistently():
    assert gateway.is_configured(), "Configure the selected paid AI provider first"
    runs = max(1, int(os.environ.get("PAID_AI_QUALITY_RUNS", "3")))

    async def evaluate():
        aligned = []
        unrelated = []
        total_cost = 0.0
        for _ in range(runs):
            aligned_score, aligned_cost = await _score_resume(
                "01-senior-backend-engineer.txt"
            )
            unrelated_score, unrelated_cost = await _score_resume(
                "02-growth-product-manager.txt"
            )
            aligned.append(aligned_score)
            unrelated.append(unrelated_score)
            total_cost += aligned_cost + unrelated_cost
        return aligned, unrelated, total_cost

    aligned, unrelated, total_cost = asyncio.run(evaluate())

    assert min(aligned) >= max(unrelated) + 15, {
        "aligned": aligned,
        "unrelated": unrelated,
        "estimated_cost_usd": total_cost,
    }
    if runs > 1:
        assert statistics.pstdev(aligned) <= 8
        assert statistics.pstdev(unrelated) <= 8
