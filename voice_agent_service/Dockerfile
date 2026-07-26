FROM python:3.12-slim

WORKDIR /app

COPY voice_agent_service/requirements.txt voice_agent_service/requirements.txt
RUN pip install --no-cache-dir -r voice_agent_service/requirements.txt

COPY voice_agent_service/ voice_agent_service/

CMD ["uvicorn", "voice_agent_service.main:app", "--host", "0.0.0.0", "--port", "8002", "--workers", "2"]
