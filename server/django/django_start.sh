#!/bin/sh
#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
# Usage: django_start.sh <command>...
#   migrate             Apply migrations and load initial data into an empty database
#   web                 Run the ASGI server
#   worker              Run the Celery worker
#   beat                Run the Celery beat scheduler
#   healthcheck         Check the local ASGI /healthz endpoint
#   worker-healthcheck  Ping the local Celery worker
# Commands run in order; the last one replaces the shell.

set -eu

wait_for_db() {
    python -c '
import os, sys, time, psycopg
params = dict(
    host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
    port=os.getenv("POSTGRES_PORT", "5432"),
    dbname=os.getenv("POSTGRES_DB", "flownexus"),
    user=os.getenv("POSTGRES_USER", "flownexus"),
    password=os.getenv("POSTGRES_PASSWORD", "flownexus"),
    connect_timeout=2,
)
deadline = time.monotonic() + int(os.getenv("DB_WAIT_TIMEOUT", "30"))
last_err = None
while time.monotonic() < deadline:
    try:
        with psycopg.connect(**params) as conn:
            conn.execute("SELECT 1")
        sys.exit(0)
    except Exception as exc:
        last_err = exc
        time.sleep(0.5)
print(f"Database not ready: {last_err}", file=sys.stderr)
sys.exit(1)
'
}

run() {
    case "$1" in
        migrate)
            wait_for_db
            python manage.py migrate --noinput
            users=$(python manage.py shell -c \
                "from django.contrib.auth import get_user_model; print(get_user_model().objects.count())" \
                | tail -n 1)
            if [ "$users" = "0" ]; then
                echo "Empty database, loading initial data..."
                python manage.py loaddata db_initial_data.json
            fi
            python manage.py load_initial_resource_types
            ;;
        web)
            wait_for_db
            exec uvicorn core.asgi:application --host 0.0.0.0 --port 8000 \
                --workers "${DJANGO_WORKERS:-2}" \
                --no-access-log \
                --timeout-graceful-shutdown 5 \
                --log-config core/uvicorn_log_config.json
            ;;
        worker)
            wait_for_db
            # gevent keeps memory low; the worker mostly waits for HTTP responses.
            exec celery -A core -q worker -P gevent -c 100
            ;;
        healthcheck)
            exec python -c "import sys, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5); sys.exit(0 if r.status == 200 else 1)"
            ;;
        worker-healthcheck)
            exec celery -A core inspect ping -d "celery@$(uname -n)" --timeout=5
            ;;
        beat)
            wait_for_db
            exec celery -A core -q beat -s /tmp/flownexus-celerybeat-schedule
            ;;
        *)
            echo "Unknown command: $1" >&2
            exit 2
            ;;
    esac
}

[ "$#" -gt 0 ] || set -- web
for command in "$@"; do
    run "$command"
done
