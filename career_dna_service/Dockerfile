# ─── Stage 1: Dependencies ───────────────────────────────────────────────────
FROM python:3.12-slim AS deps

WORKDIR /app

COPY career_dna_service/requirements.txt career_dna_service/requirements.txt

RUN pip install --no-cache-dir --prefix=/install -r career_dna_service/requirements.txt

# ─── Stage 2: Runtime ────────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

WORKDIR /app

# Copy installed dependencies from builder
COPY --from=deps /install /usr/local

# Copy application code
COPY career_dna_service/ career_dna_service/
COPY ai_gateway/ ai_gateway/
COPY authn/ authn/
COPY memory/ memory/
COPY test_support/ test_support/
COPY settings.py settings.py
COPY infra/neo4j/init.cypher infra/neo4j/init.cypher

# Catch incomplete build contexts and OpenAPI model regressions before deploy.
RUN python -c "from career_dna_service.main import app; app.openapi()"

# Non-root user for security
RUN useradd --create-home --shell /bin/bash appuser
USER appuser

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=3)" || exit 1

CMD ["uvicorn", "career_dna_service.main:app", "--host", "0.0.0.0", "--port", "8001", "--workers", "1"]
