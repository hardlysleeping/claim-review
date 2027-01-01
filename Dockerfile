FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    DATA_DIR=/data \
    AI_PRESET_HOST=host.docker.internal \
    AI_DEFAULT_ENDPOINT=http://host.docker.internal:1234/v1 \
    ALLOW_REMOTE_AI=0 \
    AI_TIMEOUT_SECONDS=180

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY form.py ai.py server.py template.pdf ./
COPY static ./static

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /data \
    && chown app:app /data

USER app

VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8080') + '/fields.json', timeout=4)" || exit 1

CMD ["python", "server.py"]
