from __future__ import annotations

import json
import math
from typing import Any, Literal

from ai_gateway import gateway

from ..models.agent import TokenUsage
from ..models.audit import AuditReport
from ..models.orchestrator import Explanation

MODE_INSTRUCTIONS = {
    "inline": (
        "Produce a concise 1-3 sentence answer the person can act on immediately. "
        "One key insight, one concrete next step. No headers or bullet points."
    ),
    "drilldown": (
        "Produce a structured response: what the data shows, why it matters for this person specifically, "
        "what the key trade-offs are, and a clear recommendation. Use bullet points for evidence. "
        "Include confidence caveats where the data is thin."
    ),
    "audit": (
        "Produce a comprehensive structured audit for a recruiter or hiring manager: "
        "summary finding, supporting evidence with source citations, risk flags, confidence level, "
        "and what additional data would increase confidence. Use headers."
    ),
    "disclosure": (
        "Produce a regulatory-grade disclosure suitable for GDPR/EEOC compliance: "
        "what data was used, what inference was made, the basis for the inference, "
        "confidence level, and the person's right to contest this inference. "
        "Be precise and avoid subjective language."
    ),
}

_SYNTHESIS_EVIDENCE_BYTES = 6_000
_SYNTHESIS_EXCERPT_BYTES = 1_500


def _split_utf8(value: str, max_bytes: int) -> list[str]:
    if len(value.encode("utf-8")) <= max_bytes:
        return [value]
    pieces: list[str] = []
    current: list[str] = []
    current_bytes = 0
    for character in value:
        char_bytes = len(character.encode("utf-8"))
        if current and current_bytes + char_bytes > max_bytes:
            pieces.append("".join(current))
            current = []
            current_bytes = 0
        current.append(character)
        current_bytes += char_bytes
    if current:
        pieces.append("".join(current))
    return pieces


def _audited_evidence_items(audit: AuditReport) -> list[dict[str, str]]:
    if not audit.grounding_verified:
        return []
    selected: list[dict[str, str]] = []
    used_bytes = 0
    for evidence in audit.evidence:
        for segment_index, excerpt in enumerate(
            _split_utf8(evidence.excerpt, _SYNTHESIS_EXCERPT_BYTES)
        ):
            excerpt_bytes = len(excerpt.encode("utf-8"))
            if selected and used_bytes + excerpt_bytes > _SYNTHESIS_EVIDENCE_BYTES:
                return selected
            selected.append({
                "source_id": evidence.source_id,
                "reference": evidence.reference,
                "segment": str(segment_index),
                "excerpt": excerpt,
            })
            used_bytes += excerpt_bytes
            if used_bytes >= _SYNTHESIS_EVIDENCE_BYTES:
                return selected
    return selected


def _normalized_text(value: str) -> str:
    return " ".join(value.split()).casefold()


def _is_extractively_grounded(value: str, sources: list[str]) -> bool:
    normalized = _normalized_text(value)
    return bool(normalized) and any(
        normalized in _normalized_text(source)
        for source in sources
    )


def _score_tier_summary(result: dict[str, Any], request_type: str) -> str | None:
    if request_type != "job_match":
        return None
    tier = result.get("tier")
    score = result.get("overall_score")
    if not isinstance(tier, str) or tier not in {"Excellent", "Strong", "Good", "Weak"}:
        return None
    if (
        isinstance(score, bool)
        or not isinstance(score, (int, float))
        or not math.isfinite(float(score))
        or not 0 <= float(score) <= 100
    ):
        return f"{tier} match."
    return f"{tier} match (overall score: {score})."


def _safe_summary(
    result: dict[str, Any],
    request_type: str,
    evidence_items: list[dict[str, str]],
) -> str:
    score_tier = _score_tier_summary(result, request_type)
    if score_tier:
        return score_tier
    if evidence_items:
        return "A grounded explanation is available from the audited source evidence."
    return "No audited source evidence was available for a grounded summary."


def _safe_reasoning(evidence_items: list[dict[str, str]]) -> str:
    if evidence_items:
        return evidence_items[0]["excerpt"]
    return "No grounded reasoning was available."


def _safe_confidence_note(
    audit: AuditReport,
    confidence: float,
) -> str | None:
    if audit.annotations:
        return "; ".join(annotation.note for annotation in audit.annotations)[:500]
    if audit.verdict != "pass":
        return f"Audit verdict: {audit.verdict}."
    if confidence < 0.70:
        return f"Reported confidence: {confidence:.2f}."
    return None


class SynthesisEngine:
    """Builds explanations from audited source excerpts, never agent prose."""

    async def synthesize(
        self,
        result: dict[str, Any],
        reasoning_trace: list,
        citations: list,
        audit: AuditReport,
        request_type: str,
        surface: str,
        confidence: float,
    ) -> tuple[dict[str, Any], Explanation, TokenUsage, float]:
        del reasoning_trace, citations
        mode = self._pick_mode(surface, request_type)
        evidence_items = _audited_evidence_items(audit)
        grounding_sources = [item["excerpt"] for item in evidence_items]
        confidence_note = _safe_confidence_note(audit, confidence)

        explanation: Explanation
        tokens = TokenUsage()
        cost_usd = 0.0
        response = None

        if evidence_items and audit.verdict != "block":
            system = (
                "You are Job Genie's Synthesis Engine. Build a clear explanation only from "
                "the audited source excerpts supplied by the caller.\n"
                f"Mode: {mode}. {MODE_INSTRUCTIONS[mode]}\n\n"
                "Rules:\n"
                "- Every factual phrase in summary, reasoning, and evidence must be an exact excerpt.\n"
                "- The agent result is not a source and must not be used to ground a claim.\n"
                "- Never combine excerpts into a new factual assertion.\n"
                "- Return JSON with summary, reasoning, evidence, and confidence_note."
            )
            decision_metadata = {
                key: result.get(key)
                for key in ("overall_score", "tier")
                if request_type == "job_match" and key in result
            }
            user = (
                f"Request type: {request_type}\n"
                f"Decision metadata (not source evidence): "
                f"{json.dumps(decision_metadata, default=str, ensure_ascii=True)}\n"
                f"Audited source excerpts: "
                f"{json.dumps(evidence_items, ensure_ascii=True)}\n"
                f"Audit verdict: {audit.verdict}\n"
                f"Confidence: {confidence:.2f}\n"
                f"Audit annotations: {[annotation.note for annotation in audit.annotations]}"
            )
            try:
                parsed, response = await gateway.generate_json(
                    task="synthesis",
                    max_tokens=1024,
                    system=system,
                    user=user,
                )
                if not isinstance(parsed, dict):
                    raise ValueError("Synthesis response must be a JSON object")
                summary = parsed.get("summary")
                reasoning = parsed.get("reasoning")
                generated_evidence = parsed.get("evidence", [])
                if not isinstance(summary, str) or not summary.strip():
                    raise ValueError("Synthesis response must include a summary")
                if not isinstance(reasoning, str) or not reasoning.strip():
                    raise ValueError("Synthesis response must include reasoning")
                if not isinstance(generated_evidence, list) or any(
                    not isinstance(item, str) or not item.strip()
                    for item in generated_evidence
                ):
                    raise ValueError("Synthesis evidence must be a list of strings")
                if not all(
                    _is_extractively_grounded(item, grounding_sources)
                    for item in (summary, reasoning, *generated_evidence)
                ):
                    raise ValueError("Synthesis response introduced ungrounded content")
                explanation = Explanation(
                    summary=summary,
                    reasoning=reasoning,
                    evidence=generated_evidence,
                    confidence_note=confidence_note,
                    mode=mode,
                )
                tokens = TokenUsage(
                    input=int(response.input_tokens),
                    output=int(response.output_tokens),
                )
                cost_usd = float(response.metadata.get("estimated_cost_usd", 0.0))
            except Exception as exc:
                failed_response = response or getattr(exc, "response", None)
                tokens = TokenUsage(
                    input=int(getattr(failed_response, "input_tokens", 0) or 0),
                    output=int(getattr(failed_response, "output_tokens", 0) or 0),
                )
                metadata = getattr(failed_response, "metadata", {}) or {}
                cost_usd = float(metadata.get("estimated_cost_usd", 0.0))
                explanation = Explanation(
                    summary=_safe_summary(result, request_type, evidence_items),
                    reasoning=_safe_reasoning(evidence_items),
                    evidence=[item["excerpt"] for item in evidence_items[:3]],
                    confidence_note=confidence_note,
                    mode=mode,
                )
        else:
            explanation = Explanation(
                summary=_safe_summary(result, request_type, evidence_items),
                reasoning=_safe_reasoning(evidence_items),
                evidence=[item["excerpt"] for item in evidence_items[:3]],
                confidence_note=confidence_note,
                mode=mode,
            )

        final_result = dict(result)
        if audit.verdict in ("annotate", "downgrade") and audit.annotations:
            final_result["_warnings"] = [
                annotation.note for annotation in audit.annotations
            ]
        return final_result, explanation, tokens, cost_usd

    def _pick_mode(
        self,
        surface: str,
        request_type: str,
    ) -> Literal["inline", "drilldown", "audit", "disclosure"]:
        if surface == "extension":
            return "inline"
        if surface == "recruiter_saas":
            return "audit"
        if request_type in ("offer_evaluation", "mentor_session", "career_map"):
            return "drilldown"
        return "inline"
