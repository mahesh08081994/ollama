# The API replica. Always on, serves the UI's requests and the SSE streams.
# No browser here: rendering and form work belong to the worker.
FROM python:3.13-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Build tools are needed for a few wheels and are not wanted in the final image.
FROM base AS builder
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --upgrade pip \
 && /opt/venv/bin/pip install -r requirements.txt

FROM base AS runtime
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Run as a non-root user. Container Apps does not require it; it is simply
# the right default for a process that parses files people upload.
RUN useradd --create-home --uid 10001 jobpilot
COPY --chown=jobpilot:jobpilot jobpilot ./jobpilot
USER jobpilot

EXPOSE 8000
# Liveness only — readiness checks the database, and Container Apps probes it
# separately so a database blip does not restart a healthy process.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/healthz', timeout=4).status==200 else 1)"

CMD ["uvicorn", "jobpilot.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
