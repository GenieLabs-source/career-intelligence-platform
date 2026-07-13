# Brain API — Endpoint Reference

Base URL (local): `http://localhost:8000`
Base URL (Career DNA internal): `http://localhost:8001`

For full contract snapshots with change history, see `docs/api-log/`.

---

## Brain API (`brain_api` — port 8000)

### POST /brain/invoke

The only endpoint any surface ever calls.

**Request**

```json
{
  "user_id": "string (UUID, required)",
  "surface": "extension | web_app | recruiter_saas (required)",
  "brain": "candidate | recruiter (required)",
  "request_type": "career_map | mentor_session | job_match | skill_gap | offer_evaluation | resume_tailor | behavioral_profile | retention_predict (required)",
  "payload": "object (required)",
  "session_id": "string (optional)",
  "confidence_required": 0.7,
  "max_latency_ms": 2000,
  "max_cost_usd": 0.05,
  "trace_id": "string (optional — UUID generated if omitted)"
}
```

**Response 200**

```json
{
  "result": "object",
  "confidence": 0.82,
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
      "confidence":      { "passed": true, "score": 0.1 },
      "reasoning_trace": { "passed": true, "score": 0.0 },
      "hallucination":   { "passed": true, "score": 0.05 }
    },
    "overall_risk_score": 0.05,
    "annotations": [{ "field": "string", "note": "string", "severity": "info | warning | critical" }],
    "confidence_adjustment": 0.0,
    "blocked_reason": null,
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

When `audit.verdict` is `annotate` or `downgrade`, `result` will contain a `_warnings` key.

**Response 422 — Auditor blocked**

```json
{
  "detail": {
    "error": "output_blocked",
    "reason": "Failed checks: ['reasoning_trace']. Risk score: 0.50",
    "audit_trace_id": "string"
  }
}
```

### GET /health

```json
{ "status": "ok", "service": "brain_api" }
```

---

## Career DNA Service (`career_dna_service` — port 8001)

Internal service. Not exposed publicly. Called only by `brain_api`.

### GET /health

```json
{ "status": "ok", "service": "career_dna" }
```

### GET /career-dna/{person_id}

Returns full Career DNA profile. 404 if not found or tombstoned.

```json
{
  "person_id": "string",
  "roles": [
    {
      "sequence": 1,
      "title": "Senior Product Manager",
      "employer": "stripe",
      "seniority": "junior | mid | senior | principal | exec",
      "function": "engineering | product | marketing | design | data | general",
      "is_current": true,
      "start_date": "2021-03-01"
    }
  ],
  "skills": [
    {
      "skill_id": "skill:python",
      "name": "Python",
      "proficiency": 0.85,
      "is_primary": true,
      "years": 5.0
    }
  ]
}
```

### POST /career-dna/trajectory

```json
// Request
{
  "current_role": "string",
  "current_seniority": "string (default: mid)",
  "target_role": "string",
  "max_years": 5,
  "limit": 20
}

// Response
{
  "comparable_cases": [...],
  "confidence": "high | medium | low",
  "basis": "exact | structural",
  "total_cases": 47
}
```

Confidence: high ≥5 cases, medium 2–4, low <2.
Layer 2 (vector) active Phase 4. Current fallback: Layer 3 structural CareerStage.

### GET /career-dna/skill-gap?candidate_id=&target_role=

```json
{
  "candidate_id": "string",
  "target_role": "string",
  "gaps": [
    {
      "skill_id": "skill:sql",
      "peers_with_skill": 37,
      "prevalence": 0.74,
      "required_proficiency": 0.72,
      "candidate_proficiency": 0.0,
      "gap_status": "missing | below_required | adequate"
    }
  ]
}
```

Skills in >40% of target-role peers at proficiency ≥0.6. Max 10 results, ranked by prevalence.

### POST /career-dna/ingest/resume

```json
// Request
{ "person_id": "string", "resume_text": "string" }

// Response 200
{
  "status": "ok",
  "person_id": "string",
  "nodes_created": 8,
  "edges_created": 10,
  "work_history_entries": 3,
  "skills_extracted": 12,
  "tokens_used": 1842
}

// Response 422
{ "detail": { "status": "error", "reason": "extraction_parse_failed", "raw": "string" } }
```

Confidence gates: `title_confidence < 0.5` → role skipped. `canonical_confidence < 0.8` → skill skipped.
Education and achievement nodes extracted but not yet written to graph — Phase 2.

### POST /career-dna/events

Write to the immutable event_log table.

```json
{
  "person_id": "string",
  "operation": "node_create | edge_create | property_update | tombstone",
  "target_type": "Person | Role | Skill | Employer | ...",
  "target_id": "string",
  "source": "string (pipeline name)",
  "new_value": "object | null",
  "old_value": "object | null",
  "confidence": "float | null",
  "trace_id": "string | null"
}
```

### POST /career-dna/outcomes

```json
{
  "person_id": "string",
  "outcome_type": "offer_accepted | offer_declined | hired | left_role | promoted",
  "role_id": "string | null",
  "metadata": "object | null"
}
```

### DELETE /career-dna/{person_id}

GDPR tombstone. Overwrites `email`, `name`, `embedding`. Sets `deleted_at`. Structure retained.

```json
{ "status": "tombstoned", "person_id": "string" }
```

---

## Error Codes

| HTTP | Meaning |
|---|---|
| 422 | Auditor blocked (brain_api) or extraction failed / invalid input |
| 404 | Person not found or tombstoned |
| 500 | Internal error — check service logs |
