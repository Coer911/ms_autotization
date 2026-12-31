# syntax=docker/dockerfile:1
# Третий контейнер: доставка Ozon для корзины Тильды.
# Dockhost: dockerFile=tilda_delivery/Dockerfile, dockerContext=. (репозиторий целиком).
# docker build -f tilda_delivery/Dockerfile .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    TZ=Europe/Moscow

WORKDIR /app
COPY tilda_delivery/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && useradd --uid 10002 --no-create-home --shell /usr/sbin/nologin delivery \
    && install -d -o delivery -g delivery -m 700 /data

COPY tilda_delivery/*.py tilda_delivery/weights.json /app/tilda_delivery/

USER delivery
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).read()"]
CMD ["python", "-m", "tilda_delivery", "serve"]
