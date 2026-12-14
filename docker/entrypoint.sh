#!/bin/sh
set -e

# The web process migrates by default; worker/beat would only race it. RUN_MIGRATIONS=0/1 overrides.
if [ "$1" = "gunicorn" ]; then
    : "${RUN_MIGRATIONS:=1}"
fi

if [ "${RUN_MIGRATIONS:-0}" = "1" ]; then
    python manage.py relabel_apps
    python manage.py migrate --noinput
fi

# For hosts that can't override the command: RUN_WORKER=1 runs Celery worker + beat beside gunicorn.
if [ "$1" = "gunicorn" ] && [ "${RUN_WORKER:-0}" = "1" ]; then
    if [ -z "${REDIS_URL:-}" ]; then
        export REDIS_URL=redis://127.0.0.1:6379
        # In-memory only: due work lives in the database, so a restart loses nothing but queued pushes.
        while true; do
            redis-server --bind 127.0.0.1 --save "" --appendonly no || true
            sleep 5
        done &
    fi
    while true; do
        celery -A config worker --beat --schedule=/tmp/celerybeat-schedule --loglevel=INFO --concurrency=1 --max-tasks-per-child=500 || true
        sleep 5
    done &
fi

exec "$@"
