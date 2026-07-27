FROM python:3.12-slim

WORKDIR /app

COPY career_dna_service/requirements.txt career_dna_service/requirements.txt
RUN pip install --no-cache-dir -r career_dna_service/requirements.txt

COPY career_dna_service/ career_dna_service/
COPY ai_gateway/ ai_gateway/
COPY authn/ authn/
COPY memory/ memory/
COPY settings.py settings.py
COPY test_support/ test_support/
COPY infra/neo4j/init.cypher infra/neo4j/init.cypher

# Discovery sessions are process-local until they move to Redis.
CMD ["uvicorn", "career_dna_service.main:app", "--host", "0.0.0.0", "--port", "8001", "--workers", "1"]
