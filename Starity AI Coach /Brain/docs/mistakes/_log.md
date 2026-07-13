# Mistakes Log

Newest first. Each entry: what failed, why, what the fix was.

---

## 2026-06-10 — career_dna_service imported brain_api.cache (wrong cross-service dependency)

**What failed:** `career_dna_service/main.py` contained `import brain_api.cache as cache` at three endpoints (trajectory, skill-gap, ingest). When the container started, it crashed with `ModuleNotFoundError: No module named 'brain_api'` on any request that hit caching.

**Why:** During Phase 4 development the Redis cache module was written inside `brain_api/cache/`. When wiring the cache into `career_dna_service/main.py`, the import was copied directly without adjusting to the package boundary. `brain_api` and `career_dna_service` are separate Docker containers — they share no filesystem.

**Fix:** Created `career_dna_service/cache.py` — a self-contained Redis cache module with identical TTLs and key-hashing as `brain_api/cache/redis_cache.py`. Replaced all `import brain_api.cache` references in `main.py` with `from . import cache`. Added `redis[asyncio]==5.2.1` to `career_dna_service/requirements.txt`. Added `REDIS_URL`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` env vars to the `career_dna_service` block in `docker-compose.yml`.

**Prevention:** Each service must be self-contained. Never import across service package boundaries. Shared logic (cache key format, TTLs) should be duplicated in each service or extracted to a shared internal library — not imported from a sibling service package.

---

## 2026-06-10 — TimescaleDB hypertable incompatible with UUID-only primary key

**What failed:** Postgres container init script (`infra/postgres/init.sql`) ran `CREATE TABLE event_log (id UUID PRIMARY KEY, ...)` followed by `SELECT create_hypertable('event_log', 'occurred_at', ...)`. TimescaleDB rejected this with: `cannot create a unique index without the column "occurred_at" (used in partitioning)`.

**Why:** TimescaleDB partitions tables by the time column (`occurred_at`). Any unique constraint — including the primary key — must include the partition column so that uniqueness can be enforced within each partition chunk. A plain `UUID PRIMARY KEY` doesn't include `occurred_at`, so TimescaleDB can't guarantee uniqueness across chunks.

**Fix:** Changed primary key definition for both hypertables (`event_log`, `episodic_memory`) from `id UUID DEFAULT uuid_generate_v4() PRIMARY KEY` to `id UUID DEFAULT uuid_generate_v4()` with a composite `PRIMARY KEY (id, occurred_at)` at the table level. Non-hypertable tables (`semantic_memory`, `behavioral_memory`, `consent_records`) were left unchanged.

**Prevention:** Any table that will become a TimescaleDB hypertable needs a composite PK that includes the partition column. This is a TimescaleDB invariant — document it in the schema header comments.

---

## 2026-06-10 — `await get_driver()` TypeError — function is not a coroutine

**What failed:** `career_dna_service/main.py` startup handler called `await get_driver()`. The container crashed on every startup with `TypeError: object AsyncBoltDriver can't be used in 'await' expression`.

**Why:** `get_driver()` in `career_dna_service/graph/neo4j_client.py` is a plain synchronous function that returns an `AsyncBoltDriver` singleton — it initialises the module-level `_driver` variable and returns it directly. It is not a coroutine. The `await` was added incorrectly.

**Fix:** Removed the `await` from the startup handler: `get_driver()` (not `await get_driver()`).

**Prevention:** Check whether a function is `async def` before `await`-ing it. Driver factories that return a singleton are typically synchronous even if the driver itself is async.

---

## 2026-06-10 — `curl` not available in `python:3.12-slim` image — Docker healthcheck failed

**What failed:** Both `career_dna_service` and `brain_api` Docker healthchecks used `["CMD", "curl", "-f", "http://localhost:800x/health"]`. The python:3.12-slim base image does not include `curl`, so the healthcheck always exited non-zero. Docker marked both services as "unhealthy", which blocked `brain_api` (which `depends_on: career_dna_service: condition: service_healthy`) from starting.

**Why:** `python:3.12-slim` strips all non-essential system packages to minimise image size. `curl` is not included. The healthcheck was written assuming a fuller base image.

**Fix:** Replaced both `curl`-based healthchecks with Python's standard library: `["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:800x/health')"]`. No additional packages needed.

**Prevention:** When using slim base images, healthchecks must use tools that are guaranteed to be present. Python is always available in Python images. Alternatively, `COPY --from=build` a tiny `wget` binary, or `apt-get install -y --no-install-recommends wget` in the Dockerfile.

---

## 2026-06-10 — Wrong Docker build context for career_dna_service

**What failed:** `career_dna_service/Dockerfile` was initially set with `context: ./career_dna_service`. This copied the package contents directly into `/app/` — so uvicorn was invoked as `main:app`, but all the relative imports inside (`from ..graph.neo4j_client import ...`) failed at startup with `ImportError: attempted relative import beyond top-level package`.

**Why:** Relative imports (`from ..X import Y`) only work when the module is run as part of a package. Running `uvicorn main:app` from `/app/` treats `main.py` as a top-level module, not as `career_dna_service.main`.

**Fix:** Changed both service build contexts to `context: .` (project root). Dockerfiles now copy the package directory into `/app/career_dna_service/` and run `uvicorn career_dna_service.main:app`. The interpreter sees the full package hierarchy and relative imports resolve correctly.

**Lesson:** Always use project-root build context when the service code uses relative imports. Per-service build context only works if the code uses absolute imports or is a flat module.

---

## 2026-06-10 — API contract doc listed wrong request types

**What happened:** `api-log/brain-invoke-v1.md` documented `discovery` and `profile_summary` as valid request types. Neither exists in `REQUEST_REGISTRY` in `decision_engine.py`. The actual registry has `resume_tailor` and `behavioral_profile` instead. Any caller using `discovery` or `profile_summary` would hit the Haiku fallback classifier, mapping silently to a different type.

**Root cause:** Docs written from spec intent rather than from the implemented code.

**Fix:** Updated `api-log/brain-invoke-v1.md` to match the 8 actual entries in `REQUEST_REGISTRY`. Updated payload field table to match `_build_goal()` in `main.py`.

**Prevention:** After any registry change, diff `REQUEST_REGISTRY` keys against the api-log contract doc before committing.

---

## 2026-06-10 — Planner eval coverage overstated in agent overview

**What happened:** `agent-log/_overview.md` listed Planner eval coverage as "3 canonical, 1 adversarial". The actual `eval_suite()` in `planner.py` has 1 canonical and 1 adversarial. The suite is also not wired to any test runner — defined but never executed.

**Root cause:** Docs written optimistically before reading the code.

**Fix:** Updated `_overview.md` to "1 canonical, 1 adversarial". Updated `agent-log/planner.md` with the actual test cases and the gap note.

**Prevention:** Eval coverage column in the agent overview must be sourced from `agent.eval_suite()` counts, not from intent.

---
