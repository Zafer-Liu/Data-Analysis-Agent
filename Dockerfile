FROM python:3.11-slim

# System dependencies needed by Python packages:
# - unixodbc + libodbc2: pyodbc (SQL Server)
# - libgomp1: numpy / scikit-learn / onnxruntime (OpenMP)
# - libgl1 + libglib2.0-0: matplotlib chart rendering
# - curl: healthcheck
RUN apt-get update && apt-get install -y --no-install-recommends \
    unixodbc \
    libodbc2 \
    libgomp1 \
    libgl1 \
    libglib2.0-0 \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first (better layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code (static/dist/ is committed, so bundles are included)
COPY . .

# Sample data for cloud demo (Railway only, not used in local dev)
COPY deploy/samples/ /app/deploy_samples/

# Railway injects PORT env var; app.py already reads it.
# Managed cloud needs all interfaces. Self-hosted containers run in local
# mode: non-loopback clients need BAA_LOCAL_TOKEN (Authorization: Bearer,
# X-BAA-Token, or /local-auth?token=... for a browser cookie); Hooks, stdio
# MCP, workspace mounts and model configuration remain loopback-only unless
# BAA_ALLOW_REMOTE_EXEC=1 is also set.
ENV BAA_HOST=0.0.0.0
ENV BAA_SKIP_DEPENDENCY_CHECK=1
ENV BAA_WSGI=gunicorn
# Runtime sessions are intentionally memory-only in the privacy-first Web
# edition.  Keep a single worker until session coordination is externalized.
# gthread workers allow concurrent LLM streams within that single worker so
# one slow SSE response no longer blocks all other requests.
ENV BAA_WORKERS=1
ENV BAA_THREADS=8
ENV PYTHONUNBUFFERED=1

EXPOSE 5001

CMD ["python", "-u", "app.py"]
