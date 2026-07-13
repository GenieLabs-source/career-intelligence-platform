# Brain — Core

## What We're Building

The Brain is the cognitive substrate of Job Genie. It is not a job board, not an ATS, not a recommendation engine. It is a **decision infrastructure** — a system that reasons about careers the way a great advisor would: with memory, pattern recognition, and honest confidence calibration.

Any surface (website, Chrome Extension, WhatsApp, Recruiter SaaS) plugs into the Brain via a single endpoint. The Brain returns a result, a confidence score, and an explanation of why. The surface never needs to know about Neo4j, agents, or Cypher.

There are two brains sharing one codebase:
- **Candidate Brain** — helps people navigate their careers
- **Recruiter Brain** — helps hiring teams make better decisions

The structural moat is the **Career DNA graph**: a living Neo4j property graph of how people actually move through careers. It becomes non-linearly more valuable as it grows — 1k nodes gives thin results, 100k gives reliable predictions, 1M gives genuine behavioral pattern recognition.

---

## The 7 Design Principles

### 1. Confidence is a first-class citizen
Every inference carries a confidence score. The system never presents a low-confidence answer as certain. The Synthesis Engine communicates confidence explicitly — "based on 12 comparable cases" vs "based on 3 cases, treat this as directional."

### 2. Explanations are generated alongside answers, never retrofitted
The Synthesis Engine produces the explanation in the same call that produces the result. Retrofitted explanations ("now explain what you just said") are a different artifact — they describe what was said, not why the system believed it. We never do that.

### 3. Privacy by structure, not by policy
Sensitive node types (BehavioralProfile, SalaryExpectation, PersonalConstraint, DemographicSignal) have separate access gates enforced at the graph layer. A query touching Person nodes physically cannot reach BehavioralProfile without explicitly traversing HAS_BEHAVIORAL_PROFILE and passing a consent check. There is no application-layer "if user consented" scattered across the codebase.

### 4. Soft deletes only — structure is never destroyed
We never hard-delete nodes. GDPR erasure overwrites PII fields and sets `deleted_at`. The structural nodes remain for aggregate pattern computation. The immutable event log retains a tombstone record for 7 years. This is not a workaround — it is intentional: Career DNA's value comes from patterns, and patterns require structural continuity.

### 5. Every inferred property carries a confidence score
When the extraction pipeline assigns a skill, it stores a `canonical_confidence` on the edge. When a prediction agent infers a behavioral attribute, it stores a `confidence` on the row. Confidence propagates through the graph. Nothing is silently asserted at 1.0.

### 6. Canonical IDs before graph entry
All skills resolve to a canonical ID (`skill:python`, `skill:product-strategy`) before any node is written. Below 0.8 canonicalization confidence → flag for human review, never silently assign. This prevents the graph from accumulating synonyms that destroy query reliability.

### 7. The Auditor blocks, not just warns
The Auditor is not a logging layer. It is a hard gate. A verdict of `block` returns HTTP 422 to the caller — the output never reaches the surface. Target block rate is 1–5%. If it's higher, the agents are broken. If it's 0%, the Auditor is not calibrated.
