# ─── Stage 1: Dependencies ───────────────────────────────────────────────────
FROM python:3.12-slim AS deps

WORKDIR /app

COPY voice_agent_service/requirements.txt voice_agent_service/requirements.txt

RUN pip install --no-cache-dir --prefix=/install -r voice_agent_service/requirements.txt

# ─── Stage 2: Runtime ────────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

WORKDIR /app

# Copy installed dependencies from builder
COPY --from=deps /install /usr/local

# Copy application code
COPY voice_agent_service/ voice_agent_service/

# Non-root user for security
RUN useradd --create-home --shell /bin/bash appuser
USER appuser

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

EXPOSE 8002

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8002/health', timeout=3)" || exit 1

CMD ["uvicorn", "voice_agent_service.main:app", "--host", "0.0.0.0", "--port", "8002", "--workers", "2"]
