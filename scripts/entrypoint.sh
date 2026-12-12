#!/usr/bin/env sh
set -eu

echo "Waiting for database and running ResolveAI migrations..."
alembic upgrade head

echo "Starting ResolveAI API server..."
exec uvicorn resolveai.api.main:app --host 0.0.0.0 --port "${PORT:-8000}"
