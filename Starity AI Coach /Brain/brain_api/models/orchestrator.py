from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field
from .audit import AuditReport
from .agent import TokenUsage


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
    max_latency_ms: int = Field(default=2000, gt=0)
    max_cost_usd: float = Field(default=0.05, gt=0.0)
    trace_id: str | None = None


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
