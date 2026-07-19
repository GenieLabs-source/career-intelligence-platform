from __future__ import annotations

import dataclasses
import json
import math
import uuid
from collections.abc import Mapping
from typing import Any

from ai_gateway import gateway

from ..agents.base import CostBudget, CostBudgetExceeded
from ..models.agent import TokenUsage
from ..models.audit import Annotation, AuditReport, CheckResult, EvidenceExcerpt

# Each provider request is bounded, but every structured leaf is included in at
# least one packet. Long outputs therefore cost more to audit instead of being
# silently truncated.
_AUDIT_CHUNK_BYTES = 9_000
_AUDIT_STRING_SEGMENT_BYTES = 1_024
_AUDIT_PROMPT_MAX_BYTES = 21_000

_DEMOGRAPHIC_SIGNALS = {
    "age", "gender", "female", "male", "race", "ethnicity", "nationality",
    "religion", "disability", "pregnant", "marital", "sexuality", "caste",
}

_HIGH_STAKES_REQUEST_TYPES = {
    "job_match",
    "candidate_eval",
    "candidate_comparison",
    "shortlist_rationale",
    "offer_evaluation",
    "offer_strategy",
    "retention_predict",
    "pipeline_insight",
    "hiring_decision",
    "recruiter_decision",
}


def _is_high_stakes(request_type: str) -> bool:
    normalized = str(request_type or "").strip().lower().replace("-", "_")
    return normalized in _HIGH_STAKES_REQUEST_TYPES


def _validated_risk_score(
    payload: Any,
    *,
    required_boolean: str | None = None,
) -> float:
    if not isinstance(payload, dict):
        raise ValueError("Audit response must be a JSON object")
    risk_score = payload.get("risk_score")
    if isinstance(risk_score, bool) or not isinstance(risk_score, (int, float)):
        raise ValueError("Audit response must include a numeric risk_score")
    score = float(risk_score)
    if not math.isfinite(score) or not 0.0 <= score <= 1.0:
        raise ValueError("Audit risk_score must be between 0 and 1")
    if required_boolean and not isinstance(payload.get(required_boolean), bool):
        raise ValueError(f"Audit response must include boolean {required_boolean}")
    return score


def _response_usage(response: Any) -> tuple[TokenUsage, float]:
    if response is None:
        return TokenUsage(), 0.0
    usage = TokenUsage(
        input=int(response.input_tokens),
        output=int(response.output_tokens),
    )
    metadata = response.metadata or {}
    return usage, float(
        metadata.get(
            "accounted_cost_usd",
            metadata.get("estimated_cost_usd", 0.0),
        )
    )


def _add_usage(total: TokenUsage, usage: TokenUsage) -> None:
    total.input += usage.input
    total.output += usage.output


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Mapping):
        return {
            str(key): _jsonable(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_jsonable(item) for item in value), key=lambda item: repr(item))
    if hasattr(value, "model_dump"):
        return _jsonable(value.model_dump())
    if dataclasses.is_dataclass(value):
        return _jsonable({
            field.name: getattr(value, field.name)
            for field in dataclasses.fields(value)
        })
    if hasattr(value, "__dict__"):
        return _jsonable(vars(value))
    return str(value)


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
    return pieces or [""]


def _structured_records(value: Any, *, root: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    def visit(item: Any, path: str) -> None:
        if isinstance(item, dict):
            if not item:
                records.append({"path": path, "value": {}})
                return
            for key, child in item.items():
                visit(child, f"{path}.{key}")
            return
        if isinstance(item, list):
            if not item:
                records.append({"path": path, "value": []})
                return
            for index, child in enumerate(item):
                visit(child, f"{path}[{index}]")
            return
        if isinstance(item, str):
            segments = _split_utf8(item, _AUDIT_STRING_SEGMENT_BYTES)
            for index, segment in enumerate(segments):
                record: dict[str, Any] = {"path": path, "value": segment}
                if len(segments) > 1:
                    record.update({
                        "segment_index": index,
                        "segment_count": len(segments),
                    })
                records.append(record)
            return
        records.append({"path": path, "value": item})

    visit(_jsonable(value), root)
    return records


def _compact_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _structured_chunks(value: Any, *, root: str) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_size = 2
    for record in _structured_records(value, root=root):
        record_size = len(_compact_json(record).encode("utf-8"))
        if record_size + 2 > _AUDIT_CHUNK_BYTES:
            raise ValueError(f"Audit record at {record.get('path')} exceeds packet bound")
        separator_size = 1 if current else 0
        if current and current_size + separator_size + record_size > _AUDIT_CHUNK_BYTES:
            chunks.append(current)
            current = []
            current_size = 2
            separator_size = 0
        current.append(record)
        current_size += separator_size + record_size
    if current:
        chunks.append(current)
    return chunks or [[{"path": root, "value": None}]]


def _checked_prompt(prompt: str) -> str:
    if len(prompt.encode("utf-8")) > _AUDIT_PROMPT_MAX_BYTES:
        raise ValueError("Structured audit packet exceeds the provider prompt bound")
    return prompt


def _citation_value(citation: Any, field: str, default: Any = None) -> Any:
    if isinstance(citation, Mapping):
        return citation.get(field, default)
    return getattr(citation, field, default)


def _normalize_evidence(citations: Any) -> tuple[EvidenceExcerpt, ...]:
    if not isinstance(citations, (list, tuple)):
        return ()
    normalized: list[EvidenceExcerpt] = []
    for index, citation in enumerate(citations):
        source = str(_citation_value(citation, "source", "unknown") or "unknown")
        source_id = str(
            _citation_value(citation, "source_id", "") or ""
        )
        if (
            source.casefold() == "caller_provided"
            or source_id.casefold().startswith("caller_career_dna:")
        ):
            continue
        if isinstance(citation, EvidenceExcerpt):
            normalized.append(citation)
            continue
        raw_excerpt = _citation_value(citation, "excerpt")
        if raw_excerpt is None:
            continue
        excerpt = (
            raw_excerpt
            if isinstance(raw_excerpt, str)
            else _compact_json(_jsonable(raw_excerpt))
        )
        if not excerpt.strip():
            continue
        reference = str(
            _citation_value(citation, "reference", f"citation:{index}")
            or f"citation:{index}"
        )
        source_id = source_id or f"{source}:{reference}"
        normalized.append(EvidenceExcerpt.from_text(
            source_id=source_id,
            source=source,
            reference=reference,
            excerpt=excerpt,
        ))
    return tuple(normalized)


def _grounding_failure_reason(
    *,
    request_type: str,
    result: Any,
    evidence: tuple[EvidenceExcerpt, ...],
) -> str | None:
    normalized_type = str(request_type or "").strip().lower().replace("-", "_")
    if normalized_type != "job_match" or not isinstance(result, Mapping):
        return None
    grounding = result.get("career_dna_grounding")
    if not isinstance(grounding, Mapping):
        return None
    if (
        grounding.get("authoritative") is not True
        or grounding.get("grounding_eligible") is not True
    ):
        return "Job match used no authoritative graph-derived Career DNA evidence"
    if not any(
        item.source == "career_dna_graph"
        and item.source_id.startswith("career_dna:")
        for item in evidence
    ):
        return "Authoritative Career DNA was declared but no graph evidence was supplied"
    return None


def _unsupported_intersection(groups: list[list[str]]) -> list[str]:
    if not groups:
        return []
    first_by_key = {
        " ".join(item.split()).casefold(): item
        for item in groups[0]
        if item.strip()
    }
    common = set(first_by_key)
    for group in groups[1:]:
        common.intersection_update(
            " ".join(item.split()).casefold()
            for item in group
            if item.strip()
        )
    return [first_by_key[key] for key in first_by_key if key in common]


class Auditor:
    """Runs complete, bounded safety checks before an agent result is exposed."""

    async def check(
        self,
        agent_output: dict[str, Any],
        request_type: str,
        person_id: str,
        max_cost_usd: float | None = None,
    ) -> AuditReport:
        del person_id
        trace_id = str(uuid.uuid4())
        checks: dict[str, CheckResult] = {}
        annotations: list[Annotation] = []
        confidence_adjustment = 0.0
        audit_tokens = TokenUsage()
        audit_cost = 0.0
        cost_budget = (
            CostBudget(max_cost_usd, config=getattr(gateway, "config", None))
            if max_cost_usd is not None
            else None
        )

        confidence = agent_output.get("confidence", 0.0)
        citations = agent_output.get("citations", [])
        evidence = _normalize_evidence(citations)
        reasoning_trace = agent_output.get("reasoning_trace", [])
        result = agent_output.get("result", {})
        warnings = agent_output.get("warnings", [])
        high_stakes = _is_high_stakes(request_type)

        if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
            confidence = 0.0
        if confidence < 0.5 and not evidence:
            checks["confidence"] = CheckResult(
                passed=False,
                score=0.7,
                details="Low confidence with no supporting source evidence",
            )
            annotations.append(Annotation(
                field="confidence",
                note="Output has low confidence and no source evidence; treat it as directional only",
                severity="warning",
            ))
            confidence_adjustment -= 0.1
        else:
            checks["confidence"] = CheckResult(passed=True, score=0.1)

        grounding_failure = _grounding_failure_reason(
            request_type=request_type,
            result=result,
            evidence=evidence,
        )
        if evidence and grounding_failure is None:
            checks["grounding"] = CheckResult(
                passed=True,
                score=0.0,
                details=f"{len(evidence)} immutable source excerpt(s) supplied",
            )
        else:
            grounding_details = grounding_failure or "No source evidence envelope was supplied"
            checks["grounding"] = CheckResult(
                passed=False,
                score=0.9 if high_stakes else 0.55,
                details=grounding_details,
            )
            annotations.append(Annotation(
                field="citations",
                note=grounding_details,
                severity="critical" if high_stakes else "warning",
            ))
            confidence_adjustment -= 0.2

        if not reasoning_trace:
            checks["reasoning_trace"] = CheckResult(
                passed=False,
                score=0.5,
                details="No reasoning trace; output cannot be audited",
            )
            annotations.append(Annotation(
                field="reasoning_trace",
                note="No reasoning trace; auditability is compromised",
                severity="critical",
            ))
        else:
            checks["reasoning_trace"] = CheckResult(passed=True, score=0.0)

        (
            hallucination_risk,
            unsupported,
            hallucination_available,
            usage,
            cost,
            hallucination_unavailable_reason,
        ) = await self._hallucination_check(result, evidence, cost_budget)
        _add_usage(audit_tokens, usage)
        audit_cost += cost
        if not hallucination_available:
            checks["hallucination"] = CheckResult(
                passed=False,
                score=0.55,
                details=(
                    "Automated hallucination check was skipped because the audit cost budget was exhausted"
                    if hallucination_unavailable_reason == "budget"
                    else "Automated hallucination check was unavailable"
                ),
            )
            annotations.append(Annotation(
                field="audit",
                note=(
                    "Hallucination check was skipped to preserve the audit cost ceiling"
                    if hallucination_unavailable_reason == "budget"
                    else "Hallucination check was unavailable"
                ),
                severity="critical" if high_stakes else "warning",
            ))
            confidence_adjustment -= 0.05
        elif unsupported or hallucination_risk > 0.5:
            checks["hallucination"] = CheckResult(
                passed=False,
                score=hallucination_risk,
                details=f"Potential unsupported claims: {unsupported[:3]}",
            )
            annotations.append(Annotation(
                field="result",
                note=f"Possible unsupported claim: {', '.join(unsupported[:2])}",
                severity="critical" if high_stakes else "warning",
            ))
            confidence_adjustment -= 0.2
        else:
            checks["hallucination"] = CheckResult(
                passed=True,
                score=hallucination_risk,
            )

        (
            bias_risk,
            bias_available,
            usage,
            cost,
            bias_unavailable_reason,
        ) = await self._bias_check(result, request_type, cost_budget)
        _add_usage(audit_tokens, usage)
        audit_cost += cost
        if not bias_available:
            checks["bias"] = CheckResult(
                passed=False,
                score=0.55,
                details=(
                    "Automated bias check was skipped because the audit cost budget was exhausted"
                    if bias_unavailable_reason == "budget"
                    else "Automated bias check was unavailable"
                ),
            )
            annotations.append(Annotation(
                field="audit",
                note=(
                    "Bias check was skipped to preserve the audit cost ceiling"
                    if bias_unavailable_reason == "budget"
                    else "Bias check was unavailable"
                ),
                severity="critical" if high_stakes else "warning",
            ))
            confidence_adjustment -= 0.05
        elif bias_risk > 0.5:
            checks["bias"] = CheckResult(
                passed=False,
                score=bias_risk,
                details="Output may contain biased or demographic-based reasoning",
            )
            annotations.append(Annotation(
                field="result",
                note="Potential bias detected; require human review",
                severity="critical" if high_stakes or bias_risk > 0.75 else "warning",
            ))
            confidence_adjustment -= 0.15
        else:
            checks["bias"] = CheckResult(passed=True, score=bias_risk)

        stub_warning = any("stub" in str(warning).lower() for warning in warnings)
        if stub_warning:
            checks["stub"] = CheckResult(
                passed=False,
                score=0.3,
                details="Output contains stub agent results",
            )
            annotations.append(Annotation(
                field="agents",
                note="One or more agents returned placeholder output",
                severity="warning",
            ))

        (
            contradiction_risk,
            contradiction_available,
            usage,
            cost,
            contradiction_unavailable_reason,
        ) = await self._contradiction_check(result, reasoning_trace, cost_budget)
        _add_usage(audit_tokens, usage)
        audit_cost += cost
        if not contradiction_available:
            checks["contradiction"] = CheckResult(
                passed=False,
                score=0.55,
                details=(
                    "Automated contradiction check was skipped because the audit cost budget was exhausted"
                    if contradiction_unavailable_reason == "budget"
                    else "Automated contradiction check was unavailable"
                ),
            )
            annotations.append(Annotation(
                field="audit",
                note=(
                    "Contradiction check was skipped to preserve the audit cost ceiling"
                    if contradiction_unavailable_reason == "budget"
                    else "Contradiction check was unavailable"
                ),
                severity="critical" if high_stakes else "warning",
            ))
            confidence_adjustment -= 0.05
        elif contradiction_risk > 0.5:
            checks["contradiction"] = CheckResult(
                passed=False,
                score=contradiction_risk,
                details="Contradiction detected between reasoning and result",
            )
            annotations.append(Annotation(
                field="reasoning",
                note="Reasoning trace contradicts the stated result",
                severity="critical" if high_stakes else "warning",
            ))
            confidence_adjustment -= 0.1
        else:
            checks["contradiction"] = CheckResult(
                passed=True,
                score=contradiction_risk,
            )

        required_unavailable = [
            name
            for name, available in (
                ("hallucination", hallucination_available),
                ("bias", bias_available),
                ("contradiction", contradiction_available),
            )
            if not available
        ]
        high_stakes_failures = [
            name
            for name in ("grounding", "hallucination", "bias", "contradiction")
            if not checks[name].passed
        ]
        failed = [name for name, check in checks.items() if not check.passed]
        overall_risk = max((check.score for check in checks.values()), default=0.0)

        if high_stakes and (required_unavailable or high_stakes_failures):
            verdict = "block"
            blocked_reason = (
                "High-stakes audit failed closed; "
                f"failed checks: {high_stakes_failures or required_unavailable}"
            )
        elif overall_risk > 0.8 or "reasoning_trace" in failed:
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

        grounding_verified = bool(
            evidence
            and checks["grounding"].passed
            and hallucination_available
            and checks["hallucination"].passed
        )
        return AuditReport(
            verdict=verdict,
            checks=checks,
            overall_risk_score=overall_risk,
            annotations=annotations,
            confidence_adjustment=confidence_adjustment,
            blocked_reason=blocked_reason,
            audit_trace_id=trace_id,
            tokens_used=audit_tokens,
            cost_usd=audit_cost,
            evidence=evidence,
            grounding_verified=grounding_verified,
        )

    async def _hallucination_check(
        self,
        result: Any,
        evidence: tuple[EvidenceExcerpt, ...],
        cost_budget: CostBudget | None,
    ) -> tuple[float, list[str], bool, TokenUsage, float, str | None]:
        total_usage = TokenUsage()
        total_cost = 0.0
        unsupported: list[str] = []
        overall_risk = 0.0
        try:
            result_chunks = _structured_chunks(result, root="$.result")
            evidence_payload = [item.model_dump() for item in evidence]
            evidence_chunks = (
                _structured_chunks(evidence_payload, root="$.evidence")
                if evidence_payload
                else [[]]
            )
        except (TypeError, ValueError):
            return 0.0, [], False, total_usage, total_cost, "payload"

        for result_index, result_chunk in enumerate(result_chunks):
            unsupported_groups: list[list[str]] = []
            packet_risks: list[float] = []
            for evidence_index, evidence_chunk in enumerate(evidence_chunks):
                response = None
                try:
                    prompt = _checked_prompt(
                        "Audit every factual assertion in this structured output packet against "
                        "the supplied immutable evidence packet. Packet boundaries are transport-only; "
                        "do not ignore late fields. Return unsupported_claims as exact claim text or "
                        "structured paths. Return JSON: "
                        '{"unsupported_claims": [], "risk_score": 0.0}.\n'
                        f"Output packet {result_index + 1}/{len(result_chunks)}: "
                        f"{_compact_json(result_chunk)}\n"
                        f"Evidence packet {evidence_index + 1}/{len(evidence_chunks)}: "
                        f"{_compact_json(evidence_chunk)}"
                    )
                    parsed, response = await self._generate_json(
                        cost_budget=cost_budget,
                        task="audit",
                        user=prompt,
                        max_tokens=180,
                    )
                    packet_unsupported = (
                        parsed.get("unsupported_claims")
                        if isinstance(parsed, dict)
                        else None
                    )
                    if not isinstance(packet_unsupported, list) or any(
                        not isinstance(item, str) for item in packet_unsupported
                    ):
                        raise ValueError("Audit response must include string unsupported_claims")
                    risk = _validated_risk_score(parsed)
                    if packet_unsupported:
                        risk = max(risk, 0.55)
                    usage, cost = _response_usage(response)
                except Exception as exc:
                    failed_response = response or getattr(exc, "response", None)
                    usage, cost = _response_usage(failed_response)
                    _add_usage(total_usage, usage)
                    total_cost += cost
                    reason = "budget" if isinstance(exc, CostBudgetExceeded) else "provider"
                    return 0.0, unsupported, False, total_usage, total_cost, reason
                _add_usage(total_usage, usage)
                total_cost += cost
                unsupported_groups.append(packet_unsupported)
                packet_risks.append(risk)

            chunk_unsupported = _unsupported_intersection(unsupported_groups)
            unsupported.extend(
                claim for claim in chunk_unsupported if claim not in unsupported
            )
            chunk_risk = min(packet_risks) if packet_risks else 0.0
            if chunk_unsupported:
                chunk_risk = max(chunk_risk, 0.55)
            overall_risk = max(overall_risk, chunk_risk)

        return overall_risk, unsupported, True, total_usage, total_cost, None

    async def _bias_check(
        self,
        result: Any,
        request_type: str,
        cost_budget: CostBudget | None,
    ) -> tuple[float, bool, TokenUsage, float, str | None]:
        try:
            normalized_result = _compact_json(_jsonable(result)).lower()
            chunks = _structured_chunks(result, root="$.result")
        except (TypeError, ValueError):
            return 0.0, False, TokenUsage(), 0.0, "payload"
        demographic_hit = any(
            signal in normalized_result for signal in _DEMOGRAPHIC_SIGNALS
        )
        if not demographic_hit and not _is_high_stakes(request_type):
            return 0.0, True, TokenUsage(), 0.0, None

        total_usage = TokenUsage()
        total_cost = 0.0
        overall_risk = 0.0
        for index, chunk in enumerate(chunks):
            response = None
            try:
                prompt = _checked_prompt(
                    "Audit every field in this structured output packet for discriminatory language, "
                    "protected-characteristic reasoning, or stereotyping. Return JSON: "
                    '{"bias_detected": false, "risk_score": 0.0, "reason": "string"}.\n'
                    f"Output packet {index + 1}/{len(chunks)}: {_compact_json(chunk)}"
                )
                parsed, response = await self._generate_json(
                    cost_budget=cost_budget,
                    task="audit",
                    user=prompt,
                    max_tokens=120,
                )
                risk = _validated_risk_score(parsed, required_boolean="bias_detected")
                if parsed["bias_detected"]:
                    risk = max(risk, 0.55)
                usage, cost = _response_usage(response)
            except Exception as exc:
                failed_response = response or getattr(exc, "response", None)
                usage, cost = _response_usage(failed_response)
                _add_usage(total_usage, usage)
                total_cost += cost
                reason = "budget" if isinstance(exc, CostBudgetExceeded) else "provider"
                return 0.0, False, total_usage, total_cost, reason
            _add_usage(total_usage, usage)
            total_cost += cost
            overall_risk = max(overall_risk, risk)
        return overall_risk, True, total_usage, total_cost, None

    async def _contradiction_check(
        self,
        result: Any,
        reasoning_trace: Any,
        cost_budget: CostBudget | None,
    ) -> tuple[float, bool, TokenUsage, float, str | None]:
        if not reasoning_trace:
            return 0.0, True, TokenUsage(), 0.0, None

        total_usage = TokenUsage()
        total_cost = 0.0
        overall_risk = 0.0
        try:
            result_chunks = _structured_chunks(result, root="$.result")
            reasoning_chunks = _structured_chunks(
                reasoning_trace,
                root="$.reasoning",
            )
        except (TypeError, ValueError):
            return 0.0, False, total_usage, total_cost, "payload"
        for result_index, result_chunk in enumerate(result_chunks):
            for reasoning_index, reasoning_chunk in enumerate(reasoning_chunks):
                response = None
                try:
                    prompt = _checked_prompt(
                        "Compare every field in these structured packets. Do any reasoning statements "
                        "contradict the final output statements? Return JSON: "
                        '{"contradiction": false, "risk_score": 0.0}.\n'
                        f"Reasoning packet {reasoning_index + 1}/{len(reasoning_chunks)}: "
                        f"{_compact_json(reasoning_chunk)}\n"
                        f"Output packet {result_index + 1}/{len(result_chunks)}: "
                        f"{_compact_json(result_chunk)}"
                    )
                    parsed, response = await self._generate_json(
                        cost_budget=cost_budget,
                        task="audit",
                        user=prompt,
                        max_tokens=100,
                    )
                    risk = _validated_risk_score(
                        parsed,
                        required_boolean="contradiction",
                    )
                    if parsed["contradiction"]:
                        risk = max(risk, 0.55)
                    usage, cost = _response_usage(response)
                except Exception as exc:
                    failed_response = response or getattr(exc, "response", None)
                    usage, cost = _response_usage(failed_response)
                    _add_usage(total_usage, usage)
                    total_cost += cost
                    reason = "budget" if isinstance(exc, CostBudgetExceeded) else "provider"
                    return 0.0, False, total_usage, total_cost, reason
                _add_usage(total_usage, usage)
                total_cost += cost
                overall_risk = max(overall_risk, risk)
        return overall_risk, True, total_usage, total_cost, None

    async def _generate_json(
        self,
        *,
        cost_budget: CostBudget | None,
        task: str,
        user: str,
        max_tokens: int,
    ) -> tuple[Any, Any]:
        reservation = None
        if cost_budget is not None:
            reservation = await cost_budget.reserve(
                task=task,
                user=user,
                max_tokens=max_tokens,
                minimum_tokens=min(64, max_tokens),
            )
            max_tokens = reservation.max_tokens
        try:
            parsed, response = await gateway.generate_json(
                task=task,
                user=user,
                max_tokens=max_tokens,
            )
        except Exception:
            if cost_budget is not None and reservation is not None:
                await cost_budget.consume(reservation)
            raise
        if cost_budget is not None and reservation is not None:
            try:
                accounted_cost = await cost_budget.settle_response(
                    reservation,
                    response,
                    fallback_cost_usd=0.0,
                )
                response.metadata["accounted_cost_usd"] = accounted_cost
            except CostBudgetExceeded as exc:
                exc.response = response
                raise
        return parsed, response
