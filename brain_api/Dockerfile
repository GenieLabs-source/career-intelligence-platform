FROM python:3.12-slim

WORKDIR /app

COPY brain_api/requirements.txt brain_api/requirements.txt
RUN pip install --no-cache-dir -r brain_api/requirements.txt

COPY brain_api/ brain_api/

CMD ["uvicorn", "brain_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
