# Agent Overview

| Agent | Status | Tier | Model | Eval coverage | Last tested | Brain |
|---|---|---|---|---|---|---|
| Planner | ✅ Live | Triage | claude-haiku-4-5-20251001 | 1 canonical, 1 adversarial | 2026-06-10 | Both |
| Mentor | ✅ Live | Frontier | claude-opus-4-8 | 0 (no eval suite yet) | — | Candidate only |
| Research | ✅ Live | Reasoning | claude-sonnet-4-6 | 0 | — | Both |
| Execution | ✅ Live | Reasoning | claude-sonnet-4-6 | 0 | — | Both |
| Critic | ✅ Live | Reasoning | claude-sonnet-4-6 | 0 | — | Both |
| Simulation | ✅ Live | Reasoning | claude-sonnet-4-6 | 0 | — | Both |
| Behavioral Intelligence | ✅ Live | Reasoning | claude-sonnet-4-6 | 0 | — | Both |
| Prediction | ✅ Live | Reasoning | claude-sonnet-4-6 | 0 | — | Both |
| Career Forecasting | ✅ Live | Reasoning | claude-sonnet-4-6 | 0 | — | Candidate only |

---

## Tier definitions

| Tier | Model | Max cost/call | Role |
|---|---|---|---|
| Triage | claude-haiku-4-5-20251001 | $0.0001 | Fast classification, extraction, light checks |
| Reasoning | claude-sonnet-4-6 | $0.003 | Multi-step analysis, synthesis, evaluation |
| Frontier | claude-opus-4-8 | $0.03 | Deep mentorship — used sparingly |

## Execution strategies

**Shallow** — sequential execution, used for fast/simple request types.
```
Agent 1 → Agent 2 → result
```

**Deep** — planner first, then parallel workers, critic last.
```
Planner → [Agent A ‖ Agent B ‖ Agent C] → Critic → result
```

---

## Implementation notes

**Research agent** (`brain_api/agents/research.py`)
Real Anthropic tool_use agentic loop. Max 6 iterations. Tools: `get_career_dna`, `query_trajectory`, `query_skill_gap` — all call `career_dna_service` via httpx. Returns structured findings with confidence, data_quality, caveats.

**Execution agent** (`brain_api/agents/execution.py`)
Single Sonnet call. Reads research findings from `context["prior_outputs"]`. Produces: resume_bullets, cover_letter, action_plan, skill_plan, interview_prep.

**Critic agent** (`brain_api/agents/critic.py`)
Reviews all prior agent outputs. Verdicts: endorse | flag | reject. Returns quality_score, adjusted_confidence, issues list.

**Simulation agent** (`brain_api/agents/simulation.py`)
What-if career scenarios. Returns probabilistic outcomes (best/likely/downside) with probabilities and risk factors.

**Behavioral Intelligence agent** (`brain_api/agents/behavioral_intelligence.py`)
Consent-gated. Reads behavioral profile from Postgres, analyzes career patterns, writes back inferred attributes at confidence ≥ 0.6.

**Prediction agent** (`brain_api/agents/prediction.py`)
Calibrated predictions: retention, offer_acceptance, promotion_timeline, transition_success. Returns probability + confidence_interval [low, high].

**Career Forecasting agent** (`brain_api/agents/career_forecasting.py`)
3–5 year trajectory forecast. Returns current_state, forecast_paths with milestones, highest_leverage_move. Candidate-facing only.

---

## Auditor checks (all 5 live)

| Check | Trigger | Model | Verdict impact |
|---|---|---|---|
| Confidence validation | confidence < 0.5 with no citations | — (heuristic) | warning annotation |
| Reasoning trace presence | trace missing | — (heuristic) | block |
| Hallucination detection | result text > 50 chars | Haiku | annotate + confidence −0.20 |
| Bias detection | demographic keywords OR high-stakes request type | Haiku | annotate/block |
| Contradiction detection | reasoning trace present | Haiku | annotate + confidence −0.10 |

## Synthesis modes

| Mode | Trigger | Audience |
|---|---|---|
| inline | `surface == "extension"` or default | Chrome extension users |
| drilldown | offer_evaluation, mentor_session, career_map | Website / mobile |
| audit | `surface == "recruiter_saas"` | Recruiters / hiring managers |
| disclosure | explicit request | GDPR/EEOC compliance |
