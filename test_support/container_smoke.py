from __future__ import annotations

import argparse
import asyncio
import json
import threading
from contextlib import asynccontextmanager, contextmanager

from ai_gateway import AIGateway, AIResponse, EmbeddingGateway
from settings import Settings

from .fake_ai_server import create_server


FAKE_MODELS = {
    "default": "fake-default-model",
    "triage": "fake-triage-model",
    "reasoning": "fake-reasoning-model",
    "frontier": "fake-frontier-model",
    "extraction": "fake-extraction-model",
    "matching": "fake-matching-model",
    "synthesis": "fake-synthesis-model",
    "audit": "fake-audit-model",
    "recruiter": "fake-recruiter-model",
    "discovery": "fake-discovery-model",
    "behavioral": "fake-behavioral-model",
    "job_generation": "fake-job-generation-model",
    "embedding": "fake-embedding-model",
}


def _graph_career_dna_provenance(person_id: str) -> dict:
    return {
        "source": "career_dna_graph",
        "trust": "authoritative",
        "profile_found": True,
        "field_sources": {
            "career_dna_summary": {
                "source": "career_dna_graph",
                "trust": "authoritative",
                "reference": (
                    f"career_dna.profile:{person_id}.career_dna_summary"
                ),
            },
        },
    }


def _assert_requested_models(
    requests: list[dict],
    expected_tasks: tuple[str, ...],
) -> list[str]:
    requested_models = [
        str(request.get("model"))
        for request in requests
        if request.get("model")
    ]
    expected_models = {FAKE_MODELS[task] for task in expected_tasks}
    missing = expected_models.difference(requested_models)
    assert not missing, (
        f"Expected routed model requests were not observed: {sorted(missing)}; "
        f"observed={requested_models}"
    )
    assert FAKE_MODELS["default"] not in requested_models
    return sorted(set(requested_models))


@contextmanager
def fake_config():
    server = create_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}/v1"
        config = Settings.from_env({
            "AI_PROVIDER": "openai_compatible",
            "AI_BASE_URL": base_url,
            "AI_MODEL_DEFAULT": FAKE_MODELS["default"],
            "AI_MODEL_TRIAGE": FAKE_MODELS["triage"],
            "AI_MODEL_REASONING": FAKE_MODELS["reasoning"],
            "AI_MODEL_FRONTIER": FAKE_MODELS["frontier"],
            "AI_MODEL_EXTRACTION": FAKE_MODELS["extraction"],
            "AI_MODEL_MATCHING": FAKE_MODELS["matching"],
            "AI_MODEL_SYNTHESIS": FAKE_MODELS["synthesis"],
            "AI_MODEL_AUDIT": FAKE_MODELS["audit"],
            "AI_MODEL_RECRUITER": FAKE_MODELS["recruiter"],
            "AI_MODEL_DISCOVERY": FAKE_MODELS["discovery"],
            "AI_MODEL_BEHAVIORAL": FAKE_MODELS["behavioral"],
            "AI_MODEL_JOB_GENERATION": FAKE_MODELS["job_generation"],
            "AI_INPUT_COST_PER_MILLION": "1",
            "AI_OUTPUT_COST_PER_MILLION": "2",
            "EMBEDDING_PROVIDER": "openai_compatible",
            "EMBEDDING_BASE_URL": base_url,
            "EMBEDDING_MODEL": FAKE_MODELS["embedding"],
            "EMBEDDING_DIMENSIONS": "3",
            "NEO4J_VECTOR_DIMENSIONS": "3",
        })
        yield config, server.requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


async def brain_smoke(config: Settings, requests: list[dict]) -> dict:
    import brain_api.agents.base as base_module
    import brain_api.agents.job_match_11d as match_module
    import brain_api.agents.research as research_module
    import brain_api.auditor.auditor as auditor_module
    import brain_api.orchestrator.decision_engine as decision_module
    import brain_api.synthesis.engine as synthesis_module
    from brain_api.agents.job_match_11d import JobMatch11DAgent
    from brain_api.agents.research import ResearchAgent
    from brain_api.auditor.auditor import Auditor
    from brain_api.models.agent import AgentBudget, AgentInput, MemoryHandle
    from brain_api.orchestrator.agent_coordinator import _profile_to_context
    from brain_api.orchestrator.decision_engine import DecisionEngine
    from brain_api.synthesis.engine import SynthesisEngine

    gateway = AIGateway(config)
    base_module.gateway = gateway
    base_module.app_settings = config
    match_module.app_settings = config
    research_module.gateway = gateway
    auditor_module.gateway = gateway
    decision_module.gateway = gateway
    synthesis_module.gateway = gateway

    agent_input = AgentInput(
        goal="Evaluate this opportunity",
        parameters={
            "job_title": "Senior Backend Platform Engineer",
            "company": "Acme Cloud",
            "job_description": "Build Python and FastAPI platform services.",
            "career_dna_summary": "Six years of Python backend engineering.",
            "career_dna_provenance": _graph_career_dna_provenance(
                "container-smoke-person"
            ),
        },
        memory_handle=MemoryHandle(person_id="container-smoke-person"),
        tools=[],
        budget=AgentBudget(max_cost_usd=1.0, max_latency_ms=5000, model_tier="reasoning"),
    )
    match = await JobMatch11DAgent().execute(agent_input, {})
    assert match.result["overall_score"] == 50, match.result
    assert len(match.result["dimensions"]) == 11
    assert abs(match.cost_usd - 0.00028) < 1e-9

    mismatch_input = AgentInput(
        goal="Evaluate this opportunity",
        parameters={
            "job_title": "Senior Backend Platform Engineer",
            "company": "Acme Cloud",
            "job_description": "Build Python and FastAPI platform services.",
            "career_dna_summary": (
                "Sous Chef who led kitchen service, menu planning, food safety, and inventory."
            ),
            "career_dna_provenance": _graph_career_dna_provenance(
                "container-smoke-mismatch"
            ),
        },
        memory_handle=MemoryHandle(person_id="container-smoke-mismatch"),
        tools=[],
        budget=AgentBudget(
            max_cost_usd=1.0,
            max_latency_ms=5000,
            model_tier="reasoning",
        ),
    )
    mismatch = await JobMatch11DAgent().execute(mismatch_input, {})
    assert mismatch.result["overall_score"] == 13
    assert mismatch.result["tier"] == "Weak"
    assert mismatch.result["overall_score"] < match.result["overall_score"]

    late_achievement = "LATE-ACHIEVEMENT: prevented a seven-figure reliability incident."
    late_additional = "LATE-EVIDENCE: designed an internal distributed-systems curriculum."
    evidence_padding = "Validated delivery evidence " + ("x" * 1100)
    full_context = _profile_to_context(
        "container-smoke-person",
        {
            "roles": [{
                "title": "Senior Backend Engineer",
                "employer": "FinGrid",
                "seniority": "senior",
                "is_current": True,
            }],
            "skills": [{"name": "Python"}, {"name": "FastAPI"}],
            "achievements": [
                {"description": f"{evidence_padding} #{index}"}
                for index in range(7)
            ] + [
                {"description": "Reduced latency by 38%."},
                {"description": late_achievement},
            ],
            "goals": [{"target_role": "Staff Engineer"}],
            "motivators": [{"type": "impact"}],
            "work_style": [{"dimension": "collaboration", "value": "small_team"}],
            "constraints": [{"type": "location", "description": "Remote"}],
            "hidden_strengths": [{"description": "Systems thinking"}],
            "additional_evidence": [
                {"text": f"{evidence_padding} additional #{index}"}
                for index in range(7)
            ] + [
                {"text": "Maintains an open-source benchmark."},
                {"text": late_additional},
            ],
        },
    )
    assert "Reduced latency by 38%" in full_context["career_dna_summary"]
    assert "open-source benchmark" in full_context["career_dna_summary"]
    assert full_context["goals"][0]["target_role"] == "Staff Engineer"
    assert full_context["motivators"][0]["type"] == "impact"
    assert full_context["work_style"][0]["value"] == "small_team"
    assert full_context["constraints"][0]["description"] == "Remote"
    assert full_context["hidden_strengths"][0]["description"] == "Systems thinking"
    assert late_achievement in full_context["career_dna_summary"]
    assert late_additional in full_context["career_dna_profile"]
    lossless_prompt = match_module._build_prompt({
        "job_title": "Senior Backend Platform Engineer",
        "company": "Acme Cloud",
        "job_description": "Build Python and FastAPI platform services.",
        **full_context,
    })
    assert lossless_prompt.index(late_achievement) > 6000
    assert lossless_prompt.index(late_additional) > 12000

    classification = await DecisionEngine().classify(
        request_type="custom-match-request",
        payload={"job_title": "Senior Backend Platform Engineer"},
        brain="candidate",
    )
    assert classification["agents"] == ["job_match_11d"]
    assert classification["tokens_used"] == {"input": 120, "output": 80}
    assert abs(classification["cost_usd"] - 0.00028) < 1e-9

    called_tools: list[str] = []

    async def fake_tool(self, name, tool_input, person_id):
        called_tools.append(name)
        if name == "get_career_dna":
            return {"roles": [{"title": "Senior Backend Engineer", "is_current": True}]}
        return {"status": "ok", "matches": 3}

    ResearchAgent._call_tool = fake_tool
    research_input = AgentInput(
        goal="Assess a move to Staff Engineer",
        parameters={"target_role": "Staff Engineer"},
        memory_handle=MemoryHandle(person_id="container-smoke-person"),
        tools=[],
        budget=AgentBudget(max_cost_usd=1.0, max_latency_ms=5000, model_tier="reasoning"),
    )
    research = await ResearchAgent().execute(research_input, {})
    assert called_tools == ["get_career_dna", "query_trajectory", "query_skill_gap"]
    assert research.result["data_quality"] == "high"

    audit = await Auditor().check(
        agent_output={
            "confidence": match.confidence,
            "citations": match.citations,
            "reasoning_trace": match.reasoning_trace,
            "result": match.result,
            "warnings": [],
        },
        request_type="job_match",
        person_id="container-smoke-person",
    )
    assert audit.verdict == "pass"
    final, explanation, synthesis_tokens, synthesis_cost = await SynthesisEngine().synthesize(
        result=match.result,
        reasoning_trace=match.reasoning_trace,
        citations=match.citations,
        audit=audit,
        request_type="job_match",
        surface="web_app",
        confidence=match.confidence,
    )
    assert final["tier"] == "Weak"
    assert explanation.summary == "Weak match (overall score: 50)."
    assert "evidence is incomplete" not in explanation.summary.lower()
    assert audit.tokens_used.input == 360
    assert audit.tokens_used.output == 240
    assert abs(audit.cost_usd - 0.00084) < 1e-9
    assert synthesis_tokens.input == 120
    assert synthesis_tokens.output == 80
    assert abs(synthesis_cost - 0.00028) < 1e-9
    total_cost = match.cost_usd + audit.cost_usd + synthesis_cost
    assert abs(total_cost - 0.0014) < 1e-9

    class UnavailableGateway:
        async def generate_json(self, **kwargs):
            raise RuntimeError("provider unavailable")

    auditor_module.gateway = UnavailableGateway()
    unavailable_audit = await Auditor().check(
        agent_output={
            "confidence": match.confidence,
            "citations": match.citations,
            "reasoning_trace": match.reasoning_trace,
            "result": match.result,
            "warnings": [],
        },
        request_type="job_match",
        person_id="container-smoke-person",
    )
    assert unavailable_audit.verdict == "block"
    assert "failed closed" in unavailable_audit.blocked_reason.lower()
    assert unavailable_audit.checks["hallucination"].passed is False
    assert unavailable_audit.checks["bias"].passed is False
    assert unavailable_audit.checks["contradiction"].passed is False

    class MalformedGateway:
        async def generate_json(self, **kwargs):
            return {}, AIResponse(
                text="{}",
                provider="test",
                model="fake-model",
                input_tokens=120,
                output_tokens=80,
                metadata={"estimated_cost_usd": 0.00028},
            )

    auditor_module.gateway = MalformedGateway()
    malformed_audit = await Auditor().check(
        agent_output={
            "confidence": match.confidence,
            "citations": match.citations,
            "reasoning_trace": match.reasoning_trace,
            "result": match.result,
            "warnings": [],
        },
        request_type="job_match",
        person_id="container-smoke-person",
    )
    assert malformed_audit.verdict == "block"
    assert "failed closed" in malformed_audit.blocked_reason.lower()
    assert malformed_audit.overall_risk_score == 0.55
    assert malformed_audit.tokens_used.input == 360
    assert malformed_audit.tokens_used.output == 240
    assert abs(malformed_audit.cost_usd - 0.00084) < 1e-9

    synthesis_module.gateway = MalformedGateway()
    _, malformed_explanation, malformed_tokens, malformed_cost = (
        await SynthesisEngine().synthesize(
            result=match.result,
            reasoning_trace=match.reasoning_trace,
            citations=match.citations,
            audit=audit,
            request_type="job_match",
            surface="web_app",
            confidence=match.confidence,
        )
    )
    assert malformed_explanation.reasoning == audit.evidence[0].excerpt
    assert malformed_tokens.input == 120
    assert malformed_tokens.output == 80
    assert abs(malformed_cost - 0.00028) < 1e-9

    class ContradictoryGateway:
        async def generate_json(self, **kwargs):
            prompt = kwargs.get("user", "")
            if "unsupported_claims" in prompt:
                parsed = {"unsupported_claims": ["unsupported metric"], "risk_score": 0.0}
            elif "bias_detected" in prompt:
                parsed = {"bias_detected": True, "risk_score": 0.0, "reason": "detected"}
            else:
                parsed = {"contradiction": True, "risk_score": 0.0}
            return parsed, AIResponse(text="{}", provider="test", model="fake-model")

    auditor_module.gateway = ContradictoryGateway()
    contradictory_audit = await Auditor().check(
        agent_output={
            "confidence": match.confidence,
            "citations": match.citations,
            "reasoning_trace": match.reasoning_trace,
            "result": match.result,
            "warnings": [],
        },
        request_type="job_match",
        person_id="container-smoke-person",
    )
    assert contradictory_audit.verdict == "block"
    assert "failed closed" in contradictory_audit.blocked_reason.lower()
    assert all(
        contradictory_audit.checks[name].score == 0.55
        for name in ("hallucination", "bias", "contradiction")
    )
    requested_models = _assert_requested_models(
        requests,
        ("matching", "triage", "reasoning", "audit", "synthesis"),
    )
    return {
        "status": "ok",
        "dimensions": len(match.result["dimensions"]),
        "research_tools": called_tools,
        "audit": audit.verdict,
        "audit_malformed": malformed_audit.verdict,
        "audit_outage": unavailable_audit.verdict,
        "audit_contradictory": contradictory_audit.verdict,
        "cost_usd": match.cost_usd,
        "mismatch_score": mismatch.result["overall_score"],
        "total_cost_usd": total_cost,
        "triage_cost_usd": classification["cost_usd"],
        "requested_models": requested_models,
    }


async def career_smoke(config: Settings, requests: list[dict]) -> dict:
    import career_dna_service.embeddings as embeddings
    import career_dna_service.ingestion.discovery_pipeline as discovery
    import career_dna_service.ingestion.resume_pipeline as resume_pipeline
    import career_dna_service.job_scraper.scraper as scraper
    from memory import behavioral, episodic, semantic

    gateway = AIGateway(config)
    writes: list[tuple[str, dict]] = []

    async def fake_write(query: str, params: dict):
        writes.append((query, params))

    async def fake_write_batch(statements):
        writes.extend((query, params or {}) for query, params in statements)
        return [[] for _ in statements]

    async def fake_query(query: str, params: dict | None = None):
        return []

    async def fake_canonicalize(raw_skills: list[str]):
        return [("skill:python", 1.0), ("skill:fastapi", 1.0)]

    async def fake_canonical_summary(_person_id: str) -> str:
        return "Senior Backend Engineer with Python and FastAPI experience."

    async def noop(*args, **kwargs):
        return None

    @asynccontextmanager
    async def fake_person_ingestion_guard(_person_id: str):
        yield

    resume_pipeline.gateway = gateway
    resume_pipeline.run_query = fake_query
    resume_pipeline.run_write_batch = fake_write_batch
    resume_pipeline.canonicalize_batch = fake_canonicalize
    semantic.upsert_many = noop
    semantic.person_ingestion_guard = fake_person_ingestion_guard
    behavioral.grant_consent = noop
    episodic.write_event = noop

    resume = await resume_pipeline.ingest_resume(
        "container-smoke-person",
        (
            "Currently Senior Backend Engineer at FinGrid, full-time in Remote. "
            "Python and FastAPI. Reduced API latency by 38%. Platform performance."
        ),
    )
    assert resume["status"] == "ok", resume
    assert resume["skills_written"] == 2
    misc_resume = await resume_pipeline.ingest_resume(
        "container-smoke-misc-person",
        (
            "Currently Senior Backend Engineer, full-time in Remote. Python and "
            "FastAPI. Open-source maintainer of the Latency Lab benchmark suite. "
            "https://example.test/latency-lab"
        ),
    )
    assert misc_resume["status"] == "ok"
    assert misc_resume["additional_evidence"] == 1
    assert any(
        "AdditionalEvidence" in query
        and params.get("person_id") == "container-smoke-misc-person"
        and "Latency Lab" in params.get("text", "")
        for query, params in writes
    )

    discovery.gateway = gateway
    discovery.run_write_batch = fake_write_batch
    discovery._load_canonical_summary = fake_canonical_summary
    started = await discovery.start_discovery("container-smoke-person")
    discovery._sessions[started["session_id"]]["turn_count"] = discovery.MIN_TURNS
    completed = await discovery.complete_discovery(started["session_id"])
    assert completed["extracted"]["goals"]["target_role"] == "Staff Engineer"

    scraper.gateway = gateway
    jobs = await scraper.ai_generate_jobs(
        ["senior backend engineer remote"],
        {"target_title": "Senior Backend Engineer", "skills": ["Python", "FastAPI"]},
        count=1,
    )
    assert jobs[0].title == "Senior Backend Platform Engineer"

    embeddings._embedding_gateway = EmbeddingGateway(config)
    embeddings.run_write = fake_write
    assert await embeddings.embed_role("role-1", "Senior Backend Engineer") is True
    requested_models = _assert_requested_models(
        requests,
        ("extraction", "discovery", "job_generation", "embedding"),
    )
    return {
        "status": "ok",
        "resume_tokens": resume["tokens_used"],
        "misc_evidence": misc_resume["additional_evidence"],
        "skills_written": resume["skills_written"],
        "discovery_target": completed["extracted"]["goals"]["target_role"],
        "jobs": len(jobs),
        "embedding_write": any("title_embedding" in query for query, _ in writes),
        "requested_models": requested_models,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=("brain", "career"))
    args = parser.parse_args()
    with fake_config() as (config, requests):
        result = asyncio.run(
            brain_smoke(config, requests)
            if args.service == "brain"
            else career_smoke(config, requests)
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
