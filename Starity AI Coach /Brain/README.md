# Job Genie — Brain

Pluggable cognitive backend. Any surface calls `POST /brain/invoke` and gets back a result, confidence score, and explanation. The internals (Neo4j, agents, Cypher) are invisible to the caller.

## Start

```bash
cp .env.example .env   # fill in API keys
docker-compose up --build
```

`http://localhost:8000` — Brain API  
`http://localhost:8001` — Career DNA Service  
`http://localhost:7474` — Neo4j Browser

## Docs

- [Quickstart](docs/quickstart.md) — first run, résumé ingest, first invoke
- [API Reference](docs/api.md) — all endpoints and schemas
- [Architecture](docs/architecture.md) — system design, agents, privacy model
- [Build Phases](docs/phases.md) — what's done, what's next
