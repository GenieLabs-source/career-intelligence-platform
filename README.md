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

## Testing

Install the app and test dependencies first:

```bash
python3 -m pip install -r career_dna_service/requirements.txt -r brain_api/requirements.txt
python3 -m pip install pytest pytest-asyncio
```

Run the default test suite:

```bash
python3 -m pytest -q
```

Run the focused Career DNA profile adapter tests:

```bash
python3 -m pytest -q tests/test_profile_reader.py
```

Run the CV-to-Career-DNA correlation and no-data-loss tests:

```bash
python3 -m pytest -q tests/test_cv_correlation.py tests/test_resume_ingestion_lossless.py tests/test_profile_reader.py
```

Run the AI-first job-match guardrail and lightweight traceability tests:

```bash
python3 -m pytest -q tests/test_synthetic_validation.py
```

Run the full focused Career DNA validation suite:

```bash
python3 -m pytest -q \
  tests/test_cv_correlation.py \
  tests/test_resume_ingestion_lossless.py \
  tests/test_profile_reader.py \
  tests/test_synthetic_validation.py \
  tests/test_profile_integration.py \
  tests/test_profile_browser.py
```

Run the live Neo4j integration test. This test is skipped by default and requires Neo4j to be running:

```bash
docker compose up -d neo4j
set -a; source .env; set +a
RUN_NEO4J_INTEGRATION=1 python3 -m pytest -q tests/test_profile_integration.py
```

Run the browser test. This test is skipped by default and requires Playwright:

```bash
python3 -m pip install playwright
python3 -m playwright install chromium
RUN_BROWSER_TESTS=1 python3 -m pytest -q tests/test_profile_browser.py
```

The browser test writes its Career DNA match screenshot to `testruns/browser-career-dna-ai-match.png`.

The integration and browser tests are opt-in so the normal suite stays fast and does not fail on machines without Neo4j or browser dependencies.

## Docs

- [Quickstart](docs/quickstart.md) — first run, résumé ingest, first invoke
- [API Reference](docs/api.md) — all endpoints and schemas
- [Architecture README](docs/architecture/README.md) — diagrams, runtime topology, AI-first system architecture
- [Component Design README](docs/component-design/README.md) — component-level and low-level design
- [Architecture Notes](docs/architecture.md) — original system design, agents, privacy model
- [Build Phases](docs/phases.md) — what's done, what's next
