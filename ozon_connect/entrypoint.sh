#!/bin/sh
# Volume /data на Dockhost часто принадлежит root и затирает chown из образа.
# Стартуем от root (без USER в Dockerfile), чиним владельца, затем падаем до ozon.
# docker exec мимо ENTRYPOINT: всегда зовите /entrypoint.sh python -m ozon_connect …
set -eu
if [ "$(id -u)" -eq 0 ]; then
  mkdir -p /data
  chown -R -h ozon:ozon /data
  if command -v setpriv >/dev/null 2>&1; then
    exec setpriv --reuid=10001 --regid=10001 --clear-groups -- "$@"
  fi
  if command -v runuser >/dev/null 2>&1; then
    exec runuser -u ozon -- "$@"
  fi
  echo "нет setpriv/runuser, продолжаю от root" >&2
fi
exec "$@"
