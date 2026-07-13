# Mentor Agent

**Tier:** Frontier
**Model:** claude-opus-4-8
**Max cost:** $0.03/call ($0.000015/token × ~1k tokens typical)
**Status:** ✅ Live (Phase 1)
**Brain:** Candidate only
**File:** `brain_api/agents/mentor.py`

---

## Role

The only frontier-tier agent and the only one that speaks directly to the candidate in conversational register. High-touch career coaching — ask before advising, no unsolicited advice, every claim backed by Career DNA evidence.

Used only by: `mentor_session` (deep strategy, sole agent in chain — no planner precedes it).

---

## System prompt principles (enforced in SYSTEM constant)

1. **Ask clarifying questions before giving advice** — understand the full situation first
2. **Surface what the user hasn't said** — aspirations not yet articulated, constraints not yet named
3. **Be direct and specific** — never generic advice
4. **Back every recommendation with Career DNA evidence** — if no data available, say so explicitly
5. **Acknowledge uncertainty** — if you don't know, say so
6. **No unsolicited advice** — answer the question asked, don't expand into adjacent topics uninvited

---

## Input (from AgentInput.parameters)

| Field | Type | Description |
|---|---|---|
| `message` | string | The candidate's current message |
| `conversation_history` | list | Prior turns `[{"role": "...", "content": "..."}]` |
| `career_dna_summary` | string | Graph context (currently stub: `"No Career DNA available yet."`) |

If `message` is absent, falls back to `input.goal`.

---

## Output format

```json
{
  "response": "string",
  "follow_up_questions": ["string"],
  "insights_discovered": ["string"]
}
```

`insights_discovered` — Career DNA signals that emerged during the conversation. Intended to be persisted to semantic memory (Phase 3, not yet wired).

---

## Citations

If `career_dna_summary` is populated, a single citation is appended:
```python
Citation(source="memory", reference="career_dna", excerpt="Career DNA profile used for context")
```

---

## Cost calculation

```python
cost_usd = tokens.total * 0.000015  # Opus approximate rate
```

---

## Eval suite

None defined. `eval_suite()` returns empty canonical/adversarial/bias lists.

---

## Known limitations (Phase 1)

- `career_dna_summary` is a stub — real graph context not yet injected (Phase 3)
- `insights_discovered` not yet written back to semantic memory
- No conversation history trimming — long sessions will exceed context window; sliding window needed in Phase 3
- No eval suite — highest-stakes agent, zero test coverage

---

## Changelog

| Date | Change |
|---|---|
| 2026-06-10 | Initial implementation — system prompt (5 principles), output schema, frontier tier, Indian job market expertise added to system context |
