# ADR-003 — Vectors colocated on Neo4j nodes, no separate vector store

**Date:** 2026-06-10
**Status:** Accepted

---

## Context

The trajectory query (Layer 2) uses vector cosine similarity to find roles semantically similar to the candidate's current role, as a fallback when exact title match returns fewer than 5 comparable cases. This requires a vector index over Role nodes.

We have two architectural options:
1. Store embeddings as properties on Neo4j nodes, use Neo4j 5.x's built-in vector index
2. Store embeddings in a dedicated vector store (Qdrant, Pinecone, Weaviate) and join results back to Neo4j via IDs

---

## Decision

Embeddings are stored as properties on Neo4j nodes (`p.embedding`, `r.title_embedding`, `s.embedding`). Neo4j 5.x vector indexes (1536-dim, cosine) are created directly on these properties. No separate vector store is used.

Re-evaluate at >10M nodes if query latency degrades.

Model: OpenAI `text-embedding-3-large` (1536 dimensions).

---

## Consequences

**Good:**
- Zero synchronization surface: when a Role node is written, its embedding is written in the same transaction. There is no async job that might fail and leave the vector store stale
- Trajectory query (Layer 2) can combine vector similarity with graph traversal in a single Cypher query — no application-level join across two systems
- One fewer operational dependency to manage, monitor, and pay for
- Neo4j 5.x vector index is production-grade for datasets up to ~10M nodes

**Bad / trade-offs:**
- Neo4j Community Edition has a single-node limit — at >10M nodes we'll need to either upgrade to Enterprise or extract the vector index to a dedicated store
- Neo4j's vector index is less feature-rich than Pinecone/Qdrant (no namespaces, no metadata filtering on the vector query itself — metadata filters are applied as Cypher WHERE clauses after the ANN search)
- Embedding generation at ingest time adds latency to the resume ingestion pipeline (~200ms per call to OpenAI)

---

## Alternatives Considered

- **Qdrant** — excellent vector store, but requires a sync job: every Role/Skill/Person write to Neo4j must also write to Qdrant. Any failure in the sync job creates drift. A query using stale vectors returns subtly wrong results with no error signal.
- **Pinecone** — same synchronization problem as Qdrant, plus external SaaS dependency and per-vector pricing
- **pgvector** — would require moving embeddings to Postgres, then joining back to Neo4j by ID in application code. Loses the ability to combine vector similarity with graph traversal in one query.
