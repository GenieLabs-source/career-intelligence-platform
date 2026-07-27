FROM python:3.12-slim

WORKDIR /app

COPY brain_api/requirements.txt brain_api/requirements.txt
RUN pip install --no-cache-dir -r brain_api/requirements.txt

COPY brain_api/ brain_api/
COPY ai_gateway/ ai_gateway/
COPY authn/ authn/
COPY infra/postgres/migrations/ infra/postgres/migrations/
COPY settings.py settings.py
COPY test_support/ test_support/

# Workspace, recruiter, and discovery state is process-local until persistence lands.
CMD ["uvicorn", "brain_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
