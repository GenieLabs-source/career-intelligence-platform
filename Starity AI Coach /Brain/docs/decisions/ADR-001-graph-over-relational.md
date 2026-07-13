# ADR-001 — Graph database (Neo4j) for Career DNA over relational

**Date:** 2026-06-10
**Status:** Accepted

---

## Context

Career DNA needs to answer questions like:
- "Find people who started as mid-level PMs at Series B companies and became VP of Product within 4 years."
- "What skills appear in >40% of people who hold the target role, that this candidate is missing?"
- "Traverse the CareerStage spine: which stages precede the target stage?"

These are multi-hop traversals over a connected graph. In a relational model they require multi-level self-joins with window functions — queries that are expensive to write, hard to optimize, and degrade badly as the dataset grows. A 5-hop traversal on 1M people in Postgres requires either a CTE recursive query or denormalized materialized views that must be kept in sync.

We also need to store node embeddings colocated with the nodes themselves for vector similarity search during trajectory queries (Layer 2). Doing this in Postgres requires a separate pgvector table with a foreign key, creating a synchronization surface.

---

## Decision

Use Neo4j 5.x as the primary store for Career DNA. All career structure (Person, Role, Employer, Skill, CareerStage, Outcome) lives in Neo4j. Traversal queries are written in Cypher. Vector indexes are created directly on node properties using Neo4j's built-in vector index (no separate Qdrant or Pinecone).

PostgreSQL is retained for: immutable event log, episodic memory (TimescaleDB hypertable), semantic memory (JSONB), behavioral memory (encrypted columns), consent records.

---

## Consequences

**Good:**
- Multi-hop traversal queries are idiomatic and fast in Cypher
- Vector index colocated on nodes eliminates synchronization drift
- Privacy by structure: sensitive node types are physically separated and require explicit edge traversal to reach
- Schema flexibility: adding new node types or relationship properties doesn't require migrations on existing data

**Bad / trade-offs:**
- Neo4j Community Edition has no clustering — single node only. Acceptable up to ~10M nodes, then needs Enterprise or migration to a different topology
- Team needs to learn Cypher; it is not SQL
- Transactions spanning Neo4j + Postgres require application-level saga patterns — there is no distributed ACID boundary

---

## Alternatives Considered

- **Postgres with recursive CTEs** — viable for small datasets, degrades at scale, no native vector index, joins become unwieldy for 4+ hop queries
- **Postgres + pgvector + foreign keys** — possible but creates a synchronization surface between the vector table and the node table; extra complexity with no structural benefit
- **Qdrant / Pinecone for vectors separately** — rejected because keeping a separate vector store in sync with graph node updates is an ongoing operational burden and a source of drift bugs
