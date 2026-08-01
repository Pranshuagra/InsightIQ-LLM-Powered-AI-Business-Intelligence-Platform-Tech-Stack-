# Alternative to the Python runtime, for hosts that want a container
# (Fly.io, Cloud Run, Railway with Docker, a VPS).
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_ENV=production \
    MPLCONFIGDIR=/tmp/matplotlib

WORKDIR /app

# Installed before the source so this layer caches across code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Writable at runtime; these hold temporary session data only.
RUN mkdir -p data uploads logs /tmp/matplotlib

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,sys; \
      sys.exit(0 if urllib.request.urlopen('http://localhost:8000/api/health', timeout=4).status==200 else 1)"

# One worker: session state is per process and on local disk.
CMD gunicorn app:app --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:${PORT:-8000}
