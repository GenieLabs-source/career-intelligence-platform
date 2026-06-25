from __future__ import annotations

import json
import os
from typing import Any, Literal

from anthropic import AsyncAnthropic

from ..models.orchestrator import Explanation
from ..models.audit import AuditReport

_client = AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

MODE_INSTRUCTIONS = {
    "inline": (
        "Produce a concise 1–3 sentence answer the person can act on immediately. "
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


class SynthesisEngine:
    """
    Assembles verified agent outputs into a user-facing response.
    Explanations generated alongside the result — never retrofitted.
    Four modes: inline | drilldown | audit | disclosure.
    """

    async def synthesize(
        self,
        result: dict[str, Any],
        reasoning_trace: list,
        citations: list,
        audit: AuditReport,
        request_type: str,
        surface: str,
        confidence: float,
    ) -> tuple[dict[str, Any], Explanation]:
        mode = self._pick_mode(surface, request_type)
        mode_instruction = MODE_INSTRUCTIONS[mode]

        evidence_items = [
            c.excerpt if hasattr(c, "excerpt") and c.excerpt else str(c)
            for c in citations[:5]
        ]

        system = (
            "You are Job Genie's Synthesis Engine. Assemble agent outputs into a clear, honest response.\n"
            f"Mode: {mode}. Instructions for this mode: {mode_instruction}\n\n"
            "Rules:\n"
            "- Never invent reasoning — only use the provided trace and citations\n"
            "- Be specific to this person's situation, not generic\n"
            "- Acknowledge uncertainty when confidence < 0.70\n"
            "- If audit found issues, reflect them in the confidence_note\n\n"
            "Respond with JSON:\n"
            '{"summary": "...", "reasoning": "...", "evidence": ["..."], "confidence_note": "..."}'
        )

        user = (
            f"Request type: {request_type}\n"
            f"Agent result:\n{json.dumps(result, indent=2, default=str)[:1500]}\n\n"
            f"Reasoning steps: {len(reasoning_trace)} steps taken\n"
            f"Evidence/citations: {json.dumps(evidence_items)}\n"
            f"Audit verdict: {audit.verdict}\n"
            f"Confidence: {confidence:.2f}\n"
            f"Audit annotations: {[a.note for a in audit.annotations]}\n"
        )

        try:
            response = await _client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=1024,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
            parsed = json.loads(response.content[0].text)
            explanation = Explanation(
                summary=parsed.get("summary", ""),
                reasoning=parsed.get("reasoning", ""),
                evidence=parsed.get("evidence", []),
                confidence_note=parsed.get("confidence_note"),
                mode=mode,
            )
        except Exception:
            # Graceful fallback — extract best available text from result
            best_text = (
                result.get("response") or
                result.get("findings") or
                result.get("content") or
                result.get("highest_leverage_move") or
                str(result)[:300]
            )
            explanation = Explanation(
                summary=str(best_text)[:300],
                reasoning="Direct agent output — synthesis failed",
                evidence=[str(e)[:100] for e in evidence_items[:3]],
                mode=mode,
            )

        # Annotate result with audit warnings
        final_result = dict(result)
        if audit.verdict in ("annotate", "downgrade") and audit.annotations:
            final_result["_warnings"] = [a.note for a in audit.annotations]

        return final_result, explanation

    def _pick_mode(self, surface: str, request_type: str) -> Literal["inline", "drilldown", "audit", "disclosure"]:
        if surface == "extension":
            return "inline"
        if surface == "recruiter_saas":
            return "audit"
        if request_type in ("offer_evaluation", "mentor_session", "career_map"):
            return "drilldown"
        return "inline"
