FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    HVIA_IN_DOCKER=1 \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    STREAMLIT_SERVER_HEADLESS=true

WORKDIR /app

# Runtime shared libraries: libpq/psql (for idempotent cold-start bootstrap) and libgomp1 (scikit-learn/scipy)
RUN apt-get update && apt-get install -y --no-install-recommends \
        libgomp1 \
        postgresql-client \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.docker.txt ./requirements.docker.txt
RUN pip install --no-cache-dir -r requirements.docker.txt

# Copy only runtime application packages (tests/, dumps, .env, logs excluded via .dockerignore)
COPY config/ ./config/
COPY db/ ./db/
COPY etl/ ./etl/
COPY data_quality/ ./data_quality/
COPY ai/ ./ai/
COPY analytics/ ./analytics/
COPY dashboard/ ./dashboard/
COPY docs/ ./docs/

RUN useradd --create-home --uid 10001 hvia \
    && mkdir -p /app/logs /app/reports /app/restore \
    && chown -R hvia:hvia /app

USER hvia

EXPOSE 8501

HEALTHCHECK --interval=15s --timeout=5s --start-period=45s --retries=5 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=3)"]

ENTRYPOINT ["python", "-m", "etl.docker_entrypoint"]
