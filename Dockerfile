FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt requirements-postgres.txt ./
RUN pip install --no-cache-dir -r requirements-postgres.txt \
    && useradd --create-home --uid 10001 agentos \
    && mkdir /data \
    && chown agentos:agentos /data

COPY --chown=agentos:agentos main.py ./
COPY --chown=agentos:agentos agentos/ ./agentos/
USER agentos

ENV AGENTOS_DATABASE_URL=/data/agentos.sqlite3 AGENTOS_LEGACY_DATABASE=/data/runs.sqlite3
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
