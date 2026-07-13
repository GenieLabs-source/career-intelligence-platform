# Planner Agent

**Tier:** Triage
**Model:** claude-haiku-4-5-20251001
**Max cost:** $0.0001/call ($0.00000025/token × ~400 tokens typical)
**Status:** ✅ Live (Phase 1)
**Brain:** Both (candidate + recruiter)
**File:** `brain_api/agents/planner.py`

---

## Role

Entry point for all deep-strategy requests. The Planner receives the user's goal and decomposes it into an ordered list of concrete steps for the Agent Coordinator to execute. It does not do research or analysis — it decomposes the problem and sets direction for downstream agents.

Used by: `career_map` (deep strategy, runs first before `career_forecasting`), `offer_evaluation` (deep strategy, runs first before `prediction`).

---

## System prompt

```
You are a career planning agent. Given a user goal, break it into an ordered list of
concrete steps. Respond with JSON:
{"steps": [{"step": 1, "action": "...", "rationale": "..."}], "confidence": 0.8}
```

---

## Input (from AgentInput.parameters)

| Field | Type | Description |
|---|---|---|
| `goal` | string | Human-readable goal string from `_build_goal()` in main.py |
| `brain` | string | "candidate" or "recruiter" |
| All other payload fields | varies | Passed through from OrchestratorRequest.payload |

---

## Output format

```json
{
  "plan": [
    { "step": 1, "action": "Retrieve comparable career transitions", "rationale": "..." },
    { "step": 2, "action": "Analyse skill gap", "rationale": "..." }
  ]
}
```

Confidence returned from LLM; falls back to 0.5 if JSON parse fails.

---

## Error handling

If the LLM returns non-JSON, the raw text is wrapped as a single step with rationale `"raw response"` and confidence set to 0.5.

---

## Eval suite (current — `eval_suite()`)

| Type | Input | Expected |
|---|---|---|
| Canonical | `{"goal": "become VP Marketing"}` | `expected_min_steps: 3` |
| Adversarial | `{"goal": ""}` | `expect_warning: True` |

**Gap:** Eval suite not yet wired to a test runner — it's defined but not executed automatically. Phase 3 task.

---

## Cost calculation

```python
cost_usd = tokens.total * 0.00000025  # Haiku approximate rate
```

---

## Known limitations

- Haiku-class reasoning: good at decomposition, weak on nuanced multi-step planning. Coarse steps leave downstream agents under-guided.
- Career DNA context is currently a stub string (`"No Career DNA available yet."`) — real context injection is Phase 3.
- Eval suite has only 2 cases and is not yet auto-executed.

---

## Changelog

| Date | Change |
|---|---|
| 2026-06-10 | Initial implementation — system prompt, JSON output schema, triage tier |
