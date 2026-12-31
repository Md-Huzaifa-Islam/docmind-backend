#!/bin/sh
# One image, two roles. The API applies migrations before serving.
set -e
case "$1" in
  api)
    alembic upgrade head
    exec uvicorn docmind.main:app --host 0.0.0.0 --port 8000 --workers "${API_WORKERS:-2}" --proxy-headers --forwarded-allow-ips='*'
    ;;
  worker)
    exec celery -A docmind.workers.celery_app worker --loglevel "${LOG_LEVEL:-INFO}" --concurrency "${WORKER_CONCURRENCY:-2}" -Q docmind --beat
    ;;
  *)
    exec "$@"
    ;;
esac
