# Quickstart — Run the Brain locally

## Prerequisites

- Docker + Docker Compose
- Anthropic API key (`ANTHROPIC_API_KEY`) — required for all LLM calls
- OpenAI API key (`OPENAI_API_KEY`) — optional; only needed for embedding generation (vector search). Stack runs without it; trajectory Layer 2 (vector similarity) is silently skipped.

## 1. Configure

```bash
cd Brain
cp .env.example .env
```

Edit `.env`:

```env
ANTHROPIC_API_KEY=sk-ant-...       # required
OPENAI_API_KEY=sk-...              # optional (embeddings)
NEO4J_PASSWORD=choose-a-password
POSTGRES_USER=brain
POSTGRES_PASSWORD=choose-a-password
POSTGRES_DB=brain
BRAIN_ENV=development
```

## 2. Start the stack

```bash
docker compose up --build
```

Services start in dependency order:
1. **Redis 7** (`:6379`)
2. **PostgreSQL + TimescaleDB** (`:5432`) — runs `infra/postgres/init.sql` on first boot
3. **Neo4j 5.18** (`:7474` / `:7687`) — runs `infra/neo4j/init.cypher` on first boot
4. **Career DNA Service** (`:8001`) — waits for Neo4j + Postgres + Redis healthy
5. **Brain API** (`:8000`) — waits for Career DNA Service healthy

First boot takes ~60s (Neo4j initialisation). Wait for:
```
brain_api  | INFO:     Application startup complete.
```

**Note:** Healthchecks use Python `urllib.request` — no `curl` required. The `python:3.12-slim` base image does not include `curl`.

## 3. Verify

```bash
curl http://localhost:8000/health   # {"status":"ok","service":"brain_api"}
curl http://localhost:8001/health   # {"status":"ok","service":"career_dna"}
```

## 4. Run the full demo

```bash
python3 scripts/demo.py
```

This ingests a sample résumé, fetches the Career DNA graph, then fires three brain invocations: `career_map`, `skill_gap`, and `offer_evaluation`. Prints formatted output including confidence scores, agent list, audit verdict, and synthesised answer.

Estimated cost: ~$0.10 USD.

## 5. Ingest a résumé manually

```bash
curl -X POST http://localhost:8001/career-dna/ingest/resume \
  -H "Content-Type: application/json" \
  -d '{
    "person_id": "person-001",
    "resume_text": "Jane Doe\nSenior PM at Stripe (2021–present)\nSkills: Python, SQL, Product Strategy"
  }'
```

Response:
```json
{
  "status": "ok",
  "person_id": "person-001",
  "nodes_created": 4,
  "edges_created": 4,
  "work_history_entries": 1,
  "skills_extracted": 3,
  "review_queue_size": 0
}
```

Skills with `canonical_confidence < 0.8` go to review queue, not the graph. After ingest, embedding generation for new Role nodes is triggered automatically (fire-and-forget, requires `OPENAI_API_KEY`).

## 6. Call the Brain

```bash
curl -X POST http://localhost:8000/brain/invoke \
  -H "Content-Type: application/json" \
  -d '{
    "user_id": "person-001",
    "surface": "web_app",
    "brain": {"mode": "candidate"},
    "request_type": "career_map",
    "payload": { "target_role": "VP of Product" }
  }'
```

Valid `request_type` values: `career_map`, `skill_gap`, `job_match`, `offer_evaluation`, `mentor_session`, `resume_tailor`, `behavioral_profile`, `retention_predict`

## 7. Grant behavioral consent (required before behavioral_profile requests)

```bash
curl -X POST http://localhost:8001/career-dna/consent \
  -H "Content-Type: application/json" \
  -d '{
    "person_id": "person-001",
    "purpose": "behavioral_profile",
    "scope": ["work_style", "risk_tolerance", "motivators"],
    "expires_days": 365
  }'
```

Without this, any `behavioral_profile` or `retention_predict` request returns 403.

## 8. Inspect the graph

Neo4j Browser: `http://localhost:7474`
Login: `neo4j` / your `NEO4J_PASSWORD`

```cypher
// See all Career DNA nodes
MATCH (p:Person)-[:HELD_ROLE]->(r:Role)-[:AT_EMPLOYER]->(e:Employer)
RETURN p, r, e LIMIT 25

// Check skill edges
MATCH (p:Person {id: "person-001"})-[hs:HAS_SKILL]->(s:Skill)
RETURN s.canonical_id, hs.proficiency, hs.is_primary

// Check episodic memory (Brain invocation history)
SELECT session_id, turn_type, content, occurred_at
FROM episodic_memory
WHERE person_id = 'person-001'
ORDER BY occurred_at DESC
LIMIT 20;
```

---

## Plug into your website

```python
import httpx

async def ask_brain(user_id: str, request_type: str, payload: dict):
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "http://brain-api:8000/brain/invoke",
            json={
                "user_id": user_id,
                "surface": "web_app",
                "brain": {"mode": "candidate"},
                "request_type": request_type,
                "payload": payload,
            },
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()
```

Your website never imports Neo4j, never writes Cypher, never knows about agents or models. One endpoint, one call.

---

## Stopping

```bash
docker compose down        # stop services, keep data volumes
docker compose down -v     # stop services AND wipe all data (clean slate)
```
