# ADR-002 — Canonical skill taxonomy with confidence-gated entry

**Date:** 2026-06-10
**Status:** Accepted

---

## Context

Skills are the most important edges in the Career DNA graph. Without canonicalization, the graph accumulates synonyms: "Python", "python", "Python 3", "Python programming", "py" all become separate Skill nodes. At 100k people this means skill gap queries return garbage — "Python" appears in 20% of target roles because it was fragmented across 8 variants, not 73%.

We need a way to normalize skill strings to canonical IDs before any node is written to the graph, and a policy for what to do when we're not confident in the mapping.

---

## Decision

All skills resolve to a canonical ID of the form `skill:lowercase-kebab` (e.g., `skill:python`, `skill:product-strategy`, `skill:sql`) before entering the graph. The O*NET taxonomy (≈1000 skills) is the seed. Additional skills are added as the graph grows.

The extraction pipeline attaches a `canonical_confidence` float (0.0–1.0) to each skill mapping.

**Confidence gate:**
- `canonical_confidence >= 0.8` → write to graph
- `canonical_confidence < 0.8` → flag for human review, do not write

This means some skills extracted from a resume are silently dropped rather than written incorrectly. We accept lower recall in exchange for high precision — a missing skill is recoverable (re-ingest when the taxonomy improves); a wrong canonical mapping corrupts aggregate queries permanently.

---

## Consequences

**Good:**
- Skill gap and trajectory queries are reliable because all skills resolve to the same canonical IDs
- The taxonomy improves over time as the human review queue is processed and new canonicals are added
- False positives in skill assignment are structurally prevented

**Bad / trade-offs:**
- Low-frequency or highly specialized skills (e.g., obscure domain-specific tools) will frequently fall below 0.8 confidence and go into the review queue
- The review queue requires human attention — it is not self-healing
- First version of the seed taxonomy (O*NET) is biased toward US job market terminology

---

## Alternatives Considered

- **Accept all extractions regardless of confidence** — fast to implement, but permanently corrupts aggregate queries as synonyms accumulate
- **Use fuzzy string matching (e.g., Levenshtein)** — cheap but semantically wrong; "Python" and "Perl" are similar strings but different skills
- **LLM canonicalization with no threshold** — the LLM is the canonicalization engine, but without a threshold it will silently assign low-confidence mappings; adding the threshold is the decision
