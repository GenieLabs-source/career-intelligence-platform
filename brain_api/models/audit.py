from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal
from pydantic import BaseModel


class CheckResult(BaseModel):
    passed: bool
    score: float  # 0.0–1.0 risk score
    details: str | None = None


class Annotation(BaseModel):
    field: str
    note: str
    severity: Literal["info", "warning", "critical"] = "warning"


class AuditReport(BaseModel):
    verdict: Literal["pass", "annotate", "downgrade", "block"]
    checks: dict[str, CheckResult] = {}
    overall_risk_score: float = 0.0   # 0.0–1.0
    annotations: list[Annotation] = []
    confidence_adjustment: float = 0.0  # negative = downgrade
    blocked_reason: str | None = None
    audit_trace_id: str = ""

    @classmethod
    def passing(cls, audit_trace_id: str) -> "AuditReport":
        return cls(
            verdict="pass",
            checks={},
            overall_risk_score=0.0,
            audit_trace_id=audit_trace_id,
        )
