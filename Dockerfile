FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8085 \
    DB_PATH=/data/finance.db

WORKDIR /app

RUN groupadd -g 1000 appuser \
    && useradd -u 1000 -g 1000 --create-home --shell /bin/bash appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data /app

COPY --chown=appuser:appuser app.py db.py auth.py users.py ./
COPY --chown=appuser:appuser static ./static

USER appuser

EXPOSE 8085

VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + (os.environ.get('PORT') or '8085') + '/api/health', timeout=3)"

CMD ["python3", "app.py"]
