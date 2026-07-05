FROM python:3.12-slim

WORKDIR /app

COPY career_dna_service/requirements.txt career_dna_service/requirements.txt
RUN pip install --no-cache-dir -r career_dna_service/requirements.txt

COPY career_dna_service/ career_dna_service/
COPY memory/ memory/

CMD ["uvicorn", "career_dna_service.main:app", "--host", "0.0.0.0", "--port", "8001", "--workers", "2"]
