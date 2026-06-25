# POST /brain/invoke — Contract Snapshot v1

**Captured:** 2026-06-10
**Service:** brain_api (port 8000)
**File:** `brain_api/main.py`, `brain_api/orchestrator/decision_engine.py`
**Status:** Active

---

## Request

```json
{
  "user_id": "string (UUID, required)",
  "surface": "extension | web_app | recruiter_saas (required)",
  "brain": "candidate | recruiter (required)",
  "request_type": "string (required — see registry below)",
  "payload": "object (required, shape varies by request_type)",
  "session_id": "string (optional)",
  "confidence_required": "float 0.0–1.0 (default: 0.7)",
  "max_latency_ms": "int (default: 2000)",
  "max_cost_usd": "float (default: 0.05)",
  "trace_id": "string (optional — generated as UUID if omitted)"
}
```

---

## Request Registry

Defined in `brain_api/orchestrator/decision_engine.py:REQUEST_REGISTRY`.

| request_type | Agents | Strategy | SLA |
|---|---|---|---|
| `career_map` | planner, career_forecasting | deep | considered |
| `skill_gap` | research | shallow | interactive |
| `job_match` | research, critic | shallow | real_time |
| `offer_evaluation` | planner, prediction | deep | considered |
| `mentor_session` | mentor | deep | deep |
| `resume_tailor` | research, execution | shallow | interactive |
| `behavioral_profile` | behavioral_intelligence | shallow | interactive |
| `retention_predict` | prediction | shallow | interactive |

**Unknown `request_type`:** Decision Engine calls Haiku to classify into the closest known type. Hard fallback: `["planner"]`, shallow, interactive.

### Payload fields by request_type

| request_type | Key payload fields |
|---|---|
| `career_map` | `target_role: string` |
| `skill_gap` | `target_role: string` |
| `job_match` | `job_title: string`, `job_description: string` |
| `offer_evaluation` | `offer_ctc: string`, `offer: object` |
| `mentor_session` | `message: string`, `conversation_history: list` |
| `resume_tailor` | `job_title: string` |
| `behavioral_profile` | *(no required fields)* |
| `retention_predict` | `role: string` |

---

## Response 200

```json
{
  "result": "object (content varies by request_type)",
  "confidence": "float 0.0–1.0 (adjusted downward by Auditor if needed)",
  "explanation": {
    "summary": "string",
    "reasoning": "string",
    "evidence": ["string"],
    "confidence_note": "string | null",
    "mode": "inline | drilldown | audit | disclosure"
  },
  "audit": {
    "verdict": "pass | annotate | downgrade | block",
    "checks": {
      "confidence":       { "passed": true, "score": 0.1 },
      "reasoning_trace":  { "passed": true, "score": 0.0 },
      "hallucination":    { "passed": true, "score": 0.05 }
    },
    "overall_risk_score": "float 0.0–1.0",
    "annotations": [
      { "field": "string", "note": "string", "severity": "info | warning | critical" }
    ],
    "confidence_adjustment": "float (negative = downgrade)",
    "blocked_reason": "string | null",
    "audit_trace_id": "string (UUID)"
  },
  "trace_id": "string (UUID)",
  "agents_invoked": ["planner", "career_forecasting"],
  "memory_reads": 0,
  "memory_writes": 0,
  "tokens_used": { "input": 840, "output": 310, "total": 1150 },
  "cost_usd": 0.0009,
  "latency_ms": 1240,
  "warnings": ["string"],
  "errors": []
}
```

When audit verdict is `annotate` or `downgrade`, result object will contain a `_warnings` key with annotation notes.

---

## Response 422 — Auditor block

Returned when `audit.verdict == "block"`. The output never reaches the caller.

```json
{
  "detail": {
    "error": "output_blocked",
    "reason": "Failed checks: ['reasoning_trace']. Risk score: 0.50",
    "audit_trace_id": "string (UUID)"
  }
}
```

---

## Explanation mode routing

Determined by `SynthesisEngine._pick_mode()`:

| Condition | Mode |
|---|---|
| `surface == "extension"` | `inline` |
| `surface == "recruiter_saas"` | `audit` |
| `request_type in ("offer_evaluation", "mentor_session")` | `drilldown` |
| All other `web_app` requests | `inline` |

---

## Confidence thresholds

Set by `ConfidenceController`. Source: `brain_api/orchestrator/confidence_controller.py`.

| request_type | Threshold |
|---|---|
| `offer_evaluation`, `retention_predict`, `mentor_session` | 0.80 (HIGH_STAKES) |
| All others | 0.65 (standard) |

The threshold is `max(minimum, confidence_required)` — the caller can raise but not lower the floor.

Coordinator returns `min()` confidence across all agent outputs as the ensemble confidence.

---

## Breaking change policy

Removing or renaming a top-level response field = breaking change → new contract version.
Additive changes (new keys in `result`, new checks in `audit.checks`) = non-breaking.
