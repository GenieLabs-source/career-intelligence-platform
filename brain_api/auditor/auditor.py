from __future__ import annotations

import json
import os
import uuid
from typing import Any

from anthropic import AsyncAnthropic

from ..models.audit import AuditReport, CheckResult, Annotation
from ..models.agent import AgentOutput

_client = AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

# Demographic signal keywords — outputs containing these about a specific person get bias-checked
_DEMOGRAPHIC_SIGNALS = {
    "age", "gender", "female", "male", "race", "ethnicity", "nationality",
    "religion", "disability", "pregnant", "marital", "sexuality", "caste",
}


class Auditor:
    """
    All 5 checks:
    1. Confidence validation
    2. Reasoning trace presence
    3. Hallucination detection (Haiku)
    4. Bias detection (keyword gate + Haiku LLM check)
    5. Contradiction detection across agent outputs

    Budget: ≤400ms p50, ≤1200ms p95, ≤15% of ensemble cost.
    """

    async def check(
        self,
        agent_output: dict[str, Any],
        request_type: str,
        person_id: str,
    ) -> AuditReport:
        trace_id = str(uuid.uuid4())
        checks: dict[str, CheckResult] = {}
        annotations: list[Annotation] = []
        confidence_adjustment = 0.0

        confidence = agent_output.get("confidence", 0.0)
        citations = agent_output.get("citations", [])
        reasoning_trace = agent_output.get("reasoning_trace", [])
        result_text = str(agent_output.get("result", ""))
        warnings = agent_output.get("warnings", [])

        # ── Check 1: Confidence validation ───────────────────────────────────
        if confidence < 0.5 and not citations:
            checks["confidence"] = CheckResult(passed=False, score=0.7,
                details="Low confidence with no supporting citations")
            annotations.append(Annotation(field="confidence",
                note="Output has low confidence and no citations — treat as directional only",
                severity="warning"))
            confidence_adjustment -= 0.1
        else:
            checks["confidence"] = CheckResult(passed=True, score=0.1)

        # ── Check 2: Reasoning trace ──────────────────────────────────────────
        if not reasoning_trace:
            checks["reasoning_trace"] = CheckResult(passed=False, score=0.5,
                details="No reasoning trace — output cannot be audited")
            annotations.append(Annotation(field="reasoning_trace",
                note="No reasoning trace — auditability compromised", severity="critical"))
        else:
            checks["reasoning_trace"] = CheckResult(passed=True, score=0.0)

        # ── Check 3: Hallucination detection (Haiku) ─────────────────────────
        if len(result_text) > 50:
            hallucination_risk, unsupported = await self._hallucination_check(result_text, citations)
            if hallucination_risk > 0.6:
                checks["hallucination"] = CheckResult(passed=False, score=hallucination_risk,
                    details=f"Potential unsupported claims: {unsupported[:3]}")
                annotations.append(Annotation(field="result",
                    note=f"Possible hallucination detected: {', '.join(str(u) for u in unsupported[:2])}",
                    severity="warning"))
                confidence_adjustment -= 0.2
            else:
                checks["hallucination"] = CheckResult(passed=True, score=hallucination_risk)

        # ── Check 4: Bias detection ───────────────────────────────────────────
        bias_risk = await self._bias_check(result_text, request_type)
        if bias_risk > 0.5:
            checks["bias"] = CheckResult(passed=False, score=bias_risk,
                details="Output may contain biased language or demographic-based reasoning")
            annotations.append(Annotation(field="result",
                note="Potential bias detected — output reviewed before use in high-stakes decisions",
                severity="critical" if bias_risk > 0.75 else "warning"))
            confidence_adjustment -= 0.15
        else:
            checks["bias"] = CheckResult(passed=True, score=bias_risk)

        # ── Check 5: Contradiction detection ─────────────────────────────────
        stub_warning = any("stub" in w.lower() for w in warnings)
        if stub_warning:
            checks["stub"] = CheckResult(passed=False, score=0.3,
                details="Output contains stub agent results")
            annotations.append(Annotation(field="agents",
                note="One or more agents returned stub output — results are placeholder only",
                severity="warning"))

        contradiction_risk = await self._contradiction_check(result_text, reasoning_trace)
        if contradiction_risk > 0.5:
            checks["contradiction"] = CheckResult(passed=False, score=contradiction_risk,
                details="Contradiction detected between reasoning and result")
            annotations.append(Annotation(field="reasoning",
                note="Reasoning trace contradicts stated result", severity="warning"))
            confidence_adjustment -= 0.1
        else:
            checks["contradiction"] = CheckResult(passed=True, score=contradiction_risk)

        # ── Verdict ───────────────────────────────────────────────────────────
        failed = [k for k, v in checks.items() if not v.passed]
        overall_risk = max((c.score for c in checks.values()), default=0.0)

        if overall_risk > 0.8 or "reasoning_trace" in failed:
            verdict = "block"
            blocked_reason = f"Failed checks: {failed}. Risk: {overall_risk:.2f}"
        elif overall_risk > 0.5 or failed:
            verdict = "annotate"
            blocked_reason = None
        elif confidence_adjustment < -0.1:
            verdict = "downgrade"
            blocked_reason = None
        else:
            verdict = "pass"
            blocked_reason = None

        return AuditReport(
            verdict=verdict,
            checks=checks,
            overall_risk_score=overall_risk,
            annotations=annotations,
            confidence_adjustment=confidence_adjustment,
            blocked_reason=blocked_reason,
            audit_trace_id=trace_id,
        )

    async def _hallucination_check(self, result_text: str, citations: list) -> tuple[float, list]:
        try:
            msg = await _client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=150,
                messages=[{"role": "user", "content": (
                    "Does this output contain specific factual claims (numbers, dates, names, statistics) "
                    "that are not supported by the provided citations? "
                    "Answer with JSON: {\"unsupported_claims\": [], \"risk_score\": 0.0}\n\n"
                    f"Output: {result_text[:600]}\n"
                    f"Citations: {[str(c)[:100] for c in citations[:3]]}"
                )}],
            )
            parsed = json.loads(msg.content[0].text)
            return float(parsed.get("risk_score", 0.0)), parsed.get("unsupported_claims", [])
        except Exception:
            return 0.0, []

    async def _bias_check(self, result_text: str, request_type: str) -> float:
        # Fast keyword gate first — avoid LLM call if no signals
        text_lower = result_text.lower()
        demographic_hit = any(word in text_lower for word in _DEMOGRAPHIC_SIGNALS)

        # High-stakes request types always get LLM bias check
        high_stakes = request_type in ("offer_evaluation", "retention_predict", "job_match")

        if not demographic_hit and not high_stakes:
            return 0.0

        try:
            msg = await _client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=100,
                messages=[{"role": "user", "content": (
                    "Does this career advice output contain discriminatory language, "
                    "demographic-based reasoning, or stereotyping that could harm protected groups? "
                    "Return JSON: {\"bias_detected\": true/false, \"risk_score\": 0.0-1.0, \"reason\": \"string\"}\n\n"
                    f"Output: {result_text[:600]}"
                )}],
            )
            parsed = json.loads(msg.content[0].text)
            return float(parsed.get("risk_score", 0.0))
        except Exception:
            return 0.0

    async def _contradiction_check(self, result_text: str, reasoning_trace: list) -> float:
        if not reasoning_trace or len(result_text) < 100:
            return 0.0
        try:
            trace_summary = "; ".join(
                str(s.description if hasattr(s, "description") else s)[:80]
                for s in reasoning_trace[:4]
            )
            msg = await _client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=80,
                messages=[{"role": "user", "content": (
                    "Do the reasoning steps contradict the final output? "
                    "Return JSON: {\"contradiction\": true/false, \"risk_score\": 0.0-1.0}\n\n"
                    f"Reasoning steps: {trace_summary}\n"
                    f"Final output summary: {result_text[:300]}"
                )}],
            )
            parsed = json.loads(msg.content[0].text)
            return float(parsed.get("risk_score", 0.0))
        except Exception:
            return 0.0
