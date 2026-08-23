# ─── Stage 1: Dependencies ───────────────────────────────────────────────────
FROM python:3.12-slim AS deps

WORKDIR /app

COPY brain_api/requirements.txt brain_api/requirements.txt

RUN pip install --no-cache-dir --prefix=/install -r brain_api/requirements.txt

# ─── Stage 2: Runtime ────────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

WORKDIR /app

# Copy installed dependencies from builder
COPY --from=deps /install /usr/local

# Copy application code
COPY brain_api/ brain_api/
COPY ai_gateway/ ai_gateway/
COPY authn/ authn/
COPY memory/ memory/
COPY test_support/ test_support/
COPY infra/postgres/migrations/ infra/postgres/migrations/
COPY settings.py settings.py

# Fail the image build if a local package is missing or FastAPI cannot build
# the public schema. ECS liveness alone does not exercise lazy route imports.
RUN python -c "from brain_api.main import app; app.openapi(); import brain_api.coaching.memory"

# Non-root user for security
RUN useradd --create-home --shell /bin/bash appuser
USER appuser

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["uvicorn", "brain_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
