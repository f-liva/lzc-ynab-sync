FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc curl && \
    rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
COPY ynab_sync/ ynab_sync/

RUN pip install --no-cache-dir .

RUN mkdir -p /data

EXPOSE 8080

CMD ["python3", "-m", "ynab_sync.main"]
