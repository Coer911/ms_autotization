# syntax=docker/dockerfile:1
# Второй контейнер. Корневой Dockerfile хаба этот файл не использует.
# Dockhost: dockerFile=ozon_connect/Dockerfile, dockerContext=. (репозиторий целиком).
# Именованный --build-context hub=hub в API Dockhost нет, поэтому контекст один.
# docker build -f ozon_connect/Dockerfile .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    TZ=Europe/Moscow \
    OZON_DRY_RUN=1 \
    OZON_FBS_ENABLED=0 \
    OZON_FBO_ENABLED=0 \
    OZON_DATABASE_URL=sqlite+aiosqlite:////data/ozon.sqlite3

WORKDIR /app
COPY ozon_connect/requirements-ozon.txt /tmp/requirements-ozon.txt
RUN pip install --no-cache-dir -r /tmp/requirements-ozon.txt \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin ozon \
    && mkdir -p /data \
    && chown ozon:ozon /data

COPY hub/__init__.py /app/hub/__init__.py
COPY hub/moysklad /app/hub/moysklad
COPY ozon_connect/*.py /app/ozon_connect/
COPY ozon_connect/entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh

# Без USER: entrypoint стартует от root, chown /data (volume затирает chown из образа),
# затем setpriv/runuser до uid 10001. Иначе SQLite: unable to open database file.
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).read()"]
ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "ozon_connect", "serve"]
