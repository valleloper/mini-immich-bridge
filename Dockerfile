FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PHOTO_DIR=/photos \
    CACHE_DIR=/cache \
    BIND_HOST=0.0.0.0 \
    PORT=8095

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /photos /cache \
    && chown 1000:1000 /cache

COPY immich_bridge.py /app/immich_bridge.py

EXPOSE 8095

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8095\")}/health', timeout=3)"

USER appuser

CMD ["python", "/app/immich_bridge.py"]
