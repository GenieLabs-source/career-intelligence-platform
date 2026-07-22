from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field, model_validator
from settings import settings as app_settings

from .audit import AuditReport
from .agent import TokenUsage


_MAX_INVOCATION_COST_USD = app_settings.ai_max_invocation_cost_usd


DEFAULT_REQUEST_LATENCY_MS = 30_000
REQUEST_TYPE_LATENCY_DEFAULTS_MS = {
    # Short, single-agent interactions still need room for provider latency,
    # mandatory audit checks, and synthesis.
    "job_match": 20_000,
    "job_discover": 20_000,
    "bullet_improve": 20_000,
    "skill_gap": 30_000,
    "resume_tailor": 30_000,
    "behavioral_profile": 30_000,
    "retention_predict": 30_000,
    "cover_letter": 30_000,
    "ats_score": 30_000,
    "salary_intelligence": 30_000,
    "achievement_verify": 30_000,
    # Coaching and multi-agent work should not inherit the former 2-second
    # transport deadline.
    "career_map": 45_000,
    "offer_evaluation": 45_000,
    "interview_prep": 45_000,
    "alternate_path": 45_000,
    "rejection_analysis": 45_000,
    "mentor_session": 60_000,
    # Strict recruiter workflows use the same deadline policy even when their
    # schema-preserving route helper is used instead of response synthesis.
    "recruiter_jd_discovery": 45_000,
    "recruiter_jd_rewrite": 45_000,
    "recruiter_jd_analysis": 45_000,
    "recruiter_candidate_eval": 45_000,
    "recruiter_interview_questions": 45_000,
    "recruiter_shortlist_rationale": 45_000,
    "recruiter_offer_strategy": 45_000,
    "recruiter_pipeline_insight": 45_000,
}


def default_latency_ms_for(request_type: str) -> int:
    return REQUEST_TYPE_LATENCY_DEFAULTS_MS.get(
        str(request_type or "").strip().lower(),
        DEFAULT_REQUEST_LATENCY_MS,
    )


class Explanation(BaseModel):
    summary: str
    reasoning: str
    evidence: list[str] = Field(default_factory=list)
    confidence_note: str | None = None
    mode: Literal["inline", "drilldown", "audit", "disclosure"] = "inline"


class OrchestratorRequest(BaseModel):
    user_id: str
    surface: Literal["extension", "web_app", "recruiter_saas"]
    brain: Literal["candidate", "recruiter"]
    request_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    session_id: str | None = None
    confidence_required: float = Field(default=0.7, ge=0.0, le=1.0)
    max_latency_ms: int = Field(default=DEFAULT_REQUEST_LATENCY_MS, gt=0)
    max_cost_usd: float = Field(
        default=min(0.05, _MAX_INVOCATION_COST_USD),
        gt=0.0,
        le=_MAX_INVOCATION_COST_USD,
        allow_inf_nan=False,
    )
    trace_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def apply_request_type_latency_default(cls, value):
        if not isinstance(value, dict):
            return value
        if value.get("max_latency_ms") is not None:
            return value
        return {
            **value,
            "max_latency_ms": default_latency_ms_for(value.get("request_type", "")),
        }


class OrchestratorResponse(BaseModel):
    result: dict[str, Any]
    confidence: float = Field(ge=0.0, le=1.0)
    explanation: Explanation
    audit: AuditReport
    trace_id: str
    agents_invoked: list[str] = Field(default_factory=list)
    memory_reads: int = 0
    memory_writes: int = 0
    tokens_used: TokenUsage
    cost_usd: float
    latency_ms: int
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
