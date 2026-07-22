from __future__ import annotations

import os
from pathlib import Path
import statistics
from uuid import uuid4

import httpx
import pytest


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_PAID_AI_E2E_QUALITY_TESTS") != "1",
    reason="Set RUN_PAID_AI_E2E_QUALITY_TESTS=1 to run real-provider service quality gates",
)


ROOT = Path(__file__).resolve().parents[1]
CAREER_URL = os.environ.get("CAREER_DNA_TEST_URL", "http://127.0.0.1:8001").rstrip("/")
BRAIN_URL = os.environ.get("BRAIN_TEST_URL", "http://127.0.0.1:8000").rstrip("/")
JOB = {
    "job_title": "Senior Backend Platform Engineer",
    "company": "Quality Gate Company",
    "job_description": (
        "Build and operate Python and FastAPI platform services, own distributed "
        "systems reliability, and lead backend architecture."
    ),
}


async def _upload_resume(
    client: httpx.AsyncClient,
    person_id: str,
    filename: str,
) -> tuple[dict, dict]:
    path = ROOT / "test-resumes" / filename
    response = await client.post(
        f"{CAREER_URL}/career-dna/ingest/resume/upload",
        data={"person_id": person_id},
        files={
            "file": (
                path.name,
                path.read_bytes(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert response.status_code == 200, response.text
    ingestion = response.json()
    assert ingestion["validation"]["passed"] is True, ingestion["validation"]
    assert ingestion["validation"]["correlation"]["passed"] is True
    assert ingestion["graph_status"] in {"committed", "unchanged", "reactivated"}

    profile_response = await client.get(
        f"{CAREER_URL}/career-dna/profile/{person_id}"
    )
    assert profile_response.status_code == 200, profile_response.text
    profile = profile_response.json()
    assert profile["person_id"] == person_id
    return ingestion, profile


async def _match(
    client: httpx.AsyncClient,
    person_id: str,
) -> dict:
    response = await client.post(
        f"{BRAIN_URL}/brain/invoke",
        json={
            "user_id": person_id,
            "surface": "web_app",
            "brain": "candidate",
            "request_type": "job_match",
            "payload": JOB,
            "max_latency_ms": int(
                os.environ.get("PAID_AI_E2E_MAX_LATENCY_MS", "120000")
            ),
            "max_cost_usd": float(
                os.environ.get("PAID_AI_E2E_MAX_COST_USD", "1.0")
            ),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["audit"]["verdict"] == "pass", body["audit"]
    assert body["audit"]["grounding_verified"] is True
    assert len(body["result"]["dimensions"]) == 11
    assert body["tokens_used"]["input"] > 0
    assert body["tokens_used"]["output"] > 0
    assert body["cost_usd"] > 0
    return body


async def _verify_coaching(
    client: httpx.AsyncClient,
    person_id: str,
) -> float:
    session_id = f"paid-quality-{uuid4()}"
    history: list[dict[str, str]] = []
    total_cost = 0.0
    for message in (
        "How should I present my measured API latency work for Staff Engineer scope?",
        "Which cross-team evidence should I add next?",
    ):
        response = await client.post(
            f"{BRAIN_URL}/brain/invoke",
            json={
                "user_id": person_id,
                "surface": "web_app",
                "brain": "candidate",
                "request_type": "mentor_session",
                "session_id": session_id,
                "payload": {"message": message, "conversation_history": history},
                "max_latency_ms": int(
                    os.environ.get("PAID_AI_E2E_MAX_LATENCY_MS", "120000")
                ),
                "max_cost_usd": float(
                    os.environ.get("PAID_AI_E2E_MAX_COST_USD", "1.0")
                ),
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assistant_text = str(body["result"].get("response") or "").strip()
        assert assistant_text
        assert body["audit"]["verdict"] in {"pass", "annotate"}
        total_cost += float(body["cost_usd"])
        history.extend([
            {"role": "user", "content": message},
            {"role": "assistant", "content": assistant_text},
        ])
    assert len(history) == 4
    return total_cost


@pytest.mark.asyncio
async def test_real_provider_full_career_dna_quality_cost_and_coaching_flow():
    runs = max(1, int(os.environ.get("PAID_AI_QUALITY_RUNS", "3")))
    minimum_gap = int(os.environ.get("PAID_AI_MIN_SCORE_GAP", "15"))
    aligned_id = f"paid-quality-aligned-{uuid4()}"
    unrelated_id = f"paid-quality-unrelated-{uuid4()}"
    total_cost = 0.0

    async with httpx.AsyncClient(timeout=180) as client:
        health = (await client.get(f"{BRAIN_URL}/health")).json()
        assert health["llm_provider_configured"] is True

        try:
            aligned_ingestion, aligned_profile = await _upload_resume(
                client,
                aligned_id,
                "01-senior-backend-engineer.docx",
            )
            unrelated_ingestion, unrelated_profile = await _upload_resume(
                client,
                unrelated_id,
                "02-growth-product-manager.docx",
            )
            total_cost += float(
                aligned_ingestion["ai_usage"]["total"]["estimated_cost_usd"]
            )
            total_cost += float(
                unrelated_ingestion["ai_usage"]["total"]["estimated_cost_usd"]
            )

            assert aligned_profile["summary"]["current_role"]["title"] == (
                "Senior Backend Engineer"
            )
            assert {skill["name"] for skill in aligned_profile["skills"]} >= {
                "Python",
                "FastAPI",
            }
            assert unrelated_profile["summary"]["current_role"]["title"] == (
                "Principal Product Manager"
            )

            aligned_scores: list[int] = []
            unrelated_scores: list[int] = []
            for _ in range(runs):
                aligned = await _match(client, aligned_id)
                unrelated = await _match(client, unrelated_id)
                aligned_scores.append(int(aligned["result"]["overall_score"]))
                unrelated_scores.append(int(unrelated["result"]["overall_score"]))
                total_cost += float(aligned["cost_usd"])
                total_cost += float(unrelated["cost_usd"])

            assert min(aligned_scores) >= max(unrelated_scores) + minimum_gap, {
                "provider": health["llm_provider"],
                "models": health["models"],
                "aligned": aligned_scores,
                "unrelated": unrelated_scores,
                "estimated_cost_usd": total_cost,
            }
            if runs > 1:
                assert statistics.pstdev(aligned_scores) <= 8
                assert statistics.pstdev(unrelated_scores) <= 8

            total_cost += await _verify_coaching(client, aligned_id)
            assert total_cost > 0
        finally:
            for person_id in (aligned_id, unrelated_id):
                deletion = await client.delete(
                    f"{CAREER_URL}/career-dna/{person_id}"
                )
                assert deletion.status_code == 200, deletion.text
                assert deletion.json()["status"] == "deleted"
