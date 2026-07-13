# Career DNA Service — Contract Snapshot v1

**Captured:** 2026-06-10 (updated same day — Phase 6 endpoints added)
**Service:** career_dna_service (port 8001)
**Status:** Active
**Note:** Internal service — not exposed to the public internet. Called only by brain_api.

---

## GET /health

```json
{ "status": "ok", "service": "career_dna" }
```

---

## GET /career-dna/{person_id}

Returns full Career DNA profile. 404 if person not found or tombstoned.

```json
{
  "person_id": "string",
  "roles": [
    {
      "sequence": 1,
      "title": "string (title_canonical)",
      "employer": "string (name_canonical)",
      "seniority": "junior | mid | senior | principal | exec",
      "function": "engineering | product | marketing | design | data | general",
      "is_current": "boolean",
      "start_date": "string (YYYY-MM-DD)"
    }
  ],
  "skills": [
    {
      "skill_id": "skill:canonical-id",
      "name": "string (raw name)",
      "proficiency": "float 0.0–1.0",
      "is_primary": "boolean",
      "years": "float | null"
    }
  ]
}
```

---

## POST /career-dna/trajectory

```json
// Request
{
  "current_role": "string",
  "current_seniority": "string (default: mid)",
  "target_role": "string",
  "max_years": "int (default: 5)",
  "limit": "int (default: 20)"
}

// Response
{
  "comparable_cases": [{ ... }],
  "confidence": "high | medium | low",
  "basis": "exact | structural",
  "total_cases": "int"
}
```

Confidence rules: `high` = ≥5 comparable cases, `medium` = 2–4, `low` = <2.
Layer 2 (vector) active from Phase 4. Layer 3 (structural CareerStage) is current fallback.

---

## GET /career-dna/skill-gap

Query params: `candidate_id`, `target_role`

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

Only skills appearing in >40% of target-role peers are returned. Max 10 results, ranked by prevalence.

---

## POST /career-dna/ingest/resume

```json
// Request
{ "person_id": "string", "resume_text": "string" }

// Response 200
{
  "status": "ok",
  "person_id": "string",
  "nodes_created": "int",
  "edges_created": "int",
  "work_history_entries": "int",
  "skills_extracted": "int",
  "tokens_used": "int"
}

// Response 422
{ "detail": { "status": "error", "reason": "extraction_parse_failed", "raw": "string" } }
```

Confidence gates applied: title_confidence < 0.5 → role skipped. canonical_confidence < 0.8 → skill skipped.

---

## POST /career-dna/events

Write to the immutable event_log table.

```json
// Request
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

// Response
{ "status": "ok", "event_id": "string (UUID)" }
```

---

## POST /career-dna/outcomes

```json
// Request
{
  "person_id": "string",
  "outcome_type": "offer_accepted | offer_declined | hired | left_role | promoted",
  "role_id": "string | null",
  "metadata": "object | null"
}

// Response
{ "status": "ok", "person_id": "string", "outcome_type": "string" }
```

---

## DELETE /career-dna/{person_id}

GDPR tombstone. Overwrites PII fields (`email`, `name`, `embedding`), sets `deleted_at`. Structure retained. Also invalidates person's Redis cache entries.

```json
{ "status": "tombstoned", "person_id": "string" }
```

---

## POST /career-dna/ingest/behavioral

Ingest a behavioral signal. Consent-gated — raises 403 if `behavioral_profile` consent not granted.
Fire-and-forget embedding generation triggered for new roles.

```json
// Request
{
  "person_id": "string",
  "signal_type": "session_interaction | self_assessment | career_history",
  "signal_data": "object",
  "source": "string (default: session_inference)"
}

// Response 200
{
  "status": "ok",
  "person_id": "string",
  "attributes_written": ["work_style", "risk_tolerance"],
  "attributes_inferred": 4,
  "skipped_low_confidence": 2
}

// Response 403
{ "detail": "No consent record for person=X purpose=behavioral_profile. ..." }
```

Confidence gate: only attributes with confidence ≥ 0.6 are written. Existing attribute only overwritten if new confidence ≥ existing confidence (no regression).

---

## GET /career-dna/behavioral/{person_id}

Read full behavioral profile. Consent-gated.

```json
{
  "person_id": "string",
  "profile": {
    "work_style": { "value": "deep_focus", "confidence": 0.82, "source": "career_history", "observed_at": "2026-06-10T..." },
    "risk_tolerance": { "value": "moderate", "confidence": 0.71, "source": "session_inference", "observed_at": "..." }
  },
  "attribute_count": 5
}
```

---

## POST /career-dna/consent

Grant consent for a purpose.

```json
// Request
{
  "person_id": "string",
  "purpose": "behavioral_profile | retention_predict | mentor_session",
  "scope": ["work_style", "motivators"],
  "expires_days": 365
}

// Response
{
  "status": "consent_granted",
  "person_id": "string",
  "purpose": "string",
  "scope": ["string"],
  "expires_at": "ISO-8601"
}
```

---

## DELETE /career-dna/consent/{person_id}/{purpose}

Revoke consent. All subsequent behavioral reads/writes for this purpose will be blocked.

```json
{ "status": "consent_revoked", "person_id": "string", "purpose": "string" }
```

---

## GET /career-dna/consent/{person_id}

List all consent records for a person (transparency dashboard).

```json
[
  {
    "purpose": "behavioral_profile",
    "granted": true,
    "scope": ["work_style", "risk_tolerance"],
    "granted_at": "ISO-8601",
    "expires_at": "ISO-8601",
    "revoked_at": null
  }
]
```

---

## Caching behaviour (Phase 4)

All read endpoints check Redis before querying Neo4j/Postgres:

| Endpoint | Cache TTL | Invalidated by |
|---|---|---|
| `GET /career-dna/{person_id}` | 5 min | Resume ingest, tombstone |
| `POST /career-dna/trajectory` | 24 hr | Never (trajectory data rarely changes) |
| `GET /career-dna/skill-gap` | 1 hr | Never (re-queries on TTL expiry) |

Cache key: SHA256 of serialised query params, prefixed `brain:{namespace}:{hash16}`.
