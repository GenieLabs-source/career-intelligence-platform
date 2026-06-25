# Brain — Architecture Reference

## Overview

The Brain is a pluggable cognitive backend for Job Genie. Any surface (website, Chrome Extension, WhatsApp, Recruiter SaaS) connects via a single HTTP endpoint and receives structured results with confidence scores and explainability.

```
Surface (website / extension / whatsapp)
    │
    │  POST /brain/invoke
    ▼
┌──────────────────────────────────────────┐
│  Brain API  :8000                        │
│  ├── Decision Engine                     │
│  ├── Agent Coordinator                   │
│  │   ├── Planner  (Haiku — triage) ✅    │
│  │   ├── Mentor   (Opus — frontier) ✅   │
│  │   ├── Research (Sonnet) ⬜ stub       │
│  │   ├── Execution         ⬜ stub       │
│  │   ├── Critic            ⬜ stub       │
│  │   ├── Simulation        ⬜ stub       │
│  │   ├── Behavioral Intel  ⬜ stub       │
│  │   ├── Prediction        ⬜ stub       │
│  │   └── Career Forecasting ⬜ stub      │
│  ├── Auditor / Checker                   │
│  └── Synthesis + Explainability Engine   │
└──────────────────────────────────────────┘
    │                         │
    │ HTTP :8001               │ asyncpg
    ▼                         ▼
Career DNA Service        Memory Layer (PostgreSQL)
├── Neo4j graph           ├── episodic_memory (TimescaleDB)
├── Trajectory queries    ├── semantic_memory (JSONB)
├── Skill gap queries     ├── behavioral_memory (consent-gated)
└── Resume ingestion      ├── event_log (immutable, 7yr)
                          └── consent_records
```

---

## Single Public Interface

```http
POST /brain/invoke
Content-Type: application/json

{
  "user_id": "uuid",
  "surface": "web_app",
  "brain": "candidate",
  "request_type": "career_map",
  "payload": { "target_role": "VP of Marketing" },
  "max_latency_ms": 12000,
  "confidence_required": 0.7
}
```

Full response fields:

| Field | Type | Description |
|---|---|---|
| `result` | object | The answer |
| `confidence` | float | 0.0–1.0; min across all agents, adjusted by Auditor |
| `explanation` | object | Why — generated alongside, never retrofitted |
| `audit` | object | verdict + checks + annotations + confidence_adjustment |
| `agents_invoked` | list | Which agents ran |
| `tokens_used` | object | input / output / total |
| `cost_usd` | float | Actual inference cost |
| `latency_ms` | int | Wall-clock time |
| `warnings` | list | Audit annotations, stub warnings |

---

## Request Types (Phase 1 — from `REQUEST_REGISTRY`)

| request_type | Agents | Strategy | SLA |
|---|---|---|---|
| `career_map` | planner, career_forecasting | deep | considered (p50≈4s) |
| `mentor_session` | mentor | deep | deep (p50≈20s) |
| `job_match` | research, critic | shallow | real_time (p50≈200ms) |
| `skill_gap` | research | shallow | interactive (p50≈1.5s) |
| `offer_evaluation` | planner, prediction | deep | considered |
| `resume_tailor` | research, execution | shallow | interactive |
| `behavioral_profile` | behavioral_intelligence | shallow | interactive |
| `retention_predict` | prediction | shallow | interactive |

Unknown `request_type` → Haiku fallback classifier → hard fallback to `["planner"]` shallow.

---

## Execution Strategies

**Shallow** — sequential. Each agent sees prior outputs.
```
Agent 1 → Agent 2 → result
```

**Deep** — planner first, parallel workers via `asyncio.gather()`, critic last.
```
Planner → [Worker A ‖ Worker B] → Critic → result
```

Final confidence = `min()` across all agent outputs.

---

## Model Tiers

| Tier | Model | Max cost/call | Used for |
|---|---|---|---|
| Triage | claude-haiku-4-5-20251001 | $0.0001 | Planner, intent classification, hallucination checks |
| Reasoning | claude-sonnet-4-6 | $0.003 | All stub agents, Synthesis Engine |
| Frontier | claude-opus-4-8 | $0.03 | Mentor Agent only |

---

## Confidence Thresholds

Set by `ConfidenceController`. Threshold = `max(minimum, confidence_required)`.

| request_type | Minimum threshold |
|---|---|
| `offer_evaluation`, `retention_predict`, `mentor_session` | 0.80 (HIGH_STAKES) |
| All others | 0.65 |

`should_block()` triggers if `audit_risk > 0.8` OR `confidence < threshold - 0.2`.

---

## Auditor Verdict Logic

Budget target: ≤400ms p50, ≤1200ms p95, ≤15% of ensemble cost.

```
risk > 0.8  OR  no reasoning_trace   →  block    (HTTP 422)
risk > 0.5  OR  any check failed     →  annotate  (_warnings added to result)
confidence_adjustment < -0.1         →  downgrade
else                                 →  pass
```

**Phase 1 checks:**
1. `confidence` — low confidence + no citations → risk 0.7, adjustment −0.1
2. `reasoning_trace` — absent → risk 0.5, severity critical
3. `hallucination` — Haiku checks for unsupported factual claims, risk > 0.6 → adjustment −0.2

**Phase 5 additions:** bias (Fairlearn+BERT), ethical (OPA), contradiction.

---

## Explanation Modes

Determined by `SynthesisEngine._pick_mode()` — generated alongside the result, never retrofitted.

| Condition | Mode |
|---|---|
| `surface == "extension"` | `inline` |
| `surface == "recruiter_saas"` | `audit` |
| `request_type in ("offer_evaluation", "mentor_session")` | `drilldown` |
| All other `web_app` requests | `inline` |

---

## Career DNA Graph (Neo4j 5.18)

**Constraints:** Person.id, Skill.canonical_id, Employer.canonical_id, Role.id, CareerStage.id

**Vector indexes:** Person.embedding, Role.title_embedding, Skill.embedding — 1536-dim cosine (OpenAI text-embedding-3-large). Active from Phase 4.

**Privacy tiers:**

| Node | Access |
|---|---|
| Person, Role, Skill, Employer, CareerStage | Any agent |
| BehavioralProfile, SalaryExpectation, PersonalConstraint | Explicit edge traversal + consent required |
| DemographicSignal | Auditor-only, never in agent context |

Soft delete only — PII overwritten, `deleted_at` set, structure retained for aggregates.

**Trajectory query layers:**
- Layer 1: exact title + seniority match (active)
- Layer 2: vector cosine similarity ≥0.85 (Phase 4)
- Layer 3: structural CareerStage fallback (active as fallback)

---

## Memory Layer (PostgreSQL + TimescaleDB)

| Store | Table | Pattern | Notes |
|---|---|---|---|
| Episodic | `episodic_memory` | Append-only hypertable | Conversation turns, system events |
| Semantic | `semantic_memory` | Upsert, higher-confidence wins | Goals, preferences, constraints |
| Behavioral | `behavioral_memory` | Consent gate on every read/write | Consent checked in `behavioral.py:_require_consent()` |
| Event log | `event_log` | Immutable hypertable, 7-year retention | Every graph write logged |
| Consent | `consent_records` | grant / revoke per category | `behavioral_analysis` required for behavioral reads |

**Note:** Memory layer is implemented (`memory/`) but not yet wired into `POST /brain/invoke` — episodic writes not happening on invoke. Phase 3 task.
