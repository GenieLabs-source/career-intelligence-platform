from __future__ import annotations

import hashlib
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .agent import TokenUsage


class CheckResult(BaseModel):
    passed: bool
    score: float  # 0.0–1.0 risk score
    details: str | None = None


class Annotation(BaseModel):
    field: str
    note: str
    severity: Literal["info", "warning", "critical"] = "warning"


class EvidenceExcerpt(BaseModel):
    """Hash-bound source material carried from input through audit and synthesis."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    reference: str = Field(min_length=1)
    excerpt: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def from_text(
        cls,
        *,
        source_id: str,
        source: str,
        reference: str,
        excerpt: str,
    ) -> "EvidenceExcerpt":
        digest = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
        return cls(
            source_id=source_id,
            source=source,
            reference=reference,
            excerpt=excerpt,
            content_sha256=digest,
        )

    @model_validator(mode="after")
    def validate_content_hash(self) -> "EvidenceExcerpt":
        expected = hashlib.sha256(self.excerpt.encode("utf-8")).hexdigest()
        if self.content_sha256 != expected:
            raise ValueError("Evidence excerpt does not match content_sha256")
        return self


class AuditReport(BaseModel):
    verdict: Literal["pass", "annotate", "downgrade", "block"]
    checks: dict[str, CheckResult] = Field(default_factory=dict)
    overall_risk_score: float = 0.0   # 0.0–1.0
    annotations: list[Annotation] = Field(default_factory=list)
    confidence_adjustment: float = 0.0  # negative = downgrade
    blocked_reason: str | None = None
    audit_trace_id: str = ""
    tokens_used: TokenUsage = Field(default_factory=TokenUsage)
    cost_usd: float = 0.0
    evidence: tuple[EvidenceExcerpt, ...] = Field(default_factory=tuple)
    grounding_verified: bool = False

    @classmethod
    def passing(
        cls,
        audit_trace_id: str,
        *,
        evidence: tuple[EvidenceExcerpt, ...] | list[EvidenceExcerpt] = (),
    ) -> "AuditReport":
        frozen_evidence = tuple(evidence)
        return cls(
            verdict="pass",
            checks={},
            overall_risk_score=0.0,
            audit_trace_id=audit_trace_id,
            evidence=frozen_evidence,
            grounding_verified=bool(frozen_evidence),
        )
