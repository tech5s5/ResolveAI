# ResolveAI Deployment Guide

## 1. Prerequisites
- Docker 24+ and Docker Compose v2
- `.env` copied from `.env.example` with strong secrets (`JWT_SECRET_KEY`, `ENCRYPTION_KEY`, `POSTGRES_PASSWORD`) and LLM keys (`GROQ_API_KEY`, optional `GEMINI_API_KEY`).

## 2. Production Stack Launch (Docker Compose)

```bash
cp .env.example .env
# Edit .env with production secrets
docker compose up --build -d
```

Services started:
- `postgres`: PostgreSQL 16 with persistent `postgres_data` volume and `pg_isready` health check.
- `redis`: Redis 7 AOF persistence for rate limiting, token revocation, and ephemeral caching.
- `api`: ResolveAI FastAPI service; `scripts/entrypoint.sh` runs `alembic upgrade head` (creating schema + PostgreSQL Row-Level Security policies) before starting Uvicorn.
- `nginx`: Reverse proxy on port 80 with security headers and unbuffered SSE support (`/api/v1/events/stream`).
- `otel-collector` *(optional)*: Start with `docker compose --profile observability up -d` to receive OTLP traces.

## 3. Database Migrations

```bash
# Apply migrations
alembic upgrade head

# Create a new migration
alembic revision --autogenerate -m "describe_change"
```

## 4. Backup & Recovery

### PostgreSQL Backup
```bash
docker exec resolveai-postgres pg_dump -U resolveai -Fc resolveai > resolveai_$(date +%F).dump
```

### PostgreSQL Restore
```bash
docker exec -i resolveai-postgres pg_restore -U resolveai -d resolveai --clean --if-exists < resolveai_YYYY-MM-DD.dump
```

### Vector Store & Data Volume Backup
Archive `/app/data` (`resolveai_data` Docker volume) alongside PostgreSQL dumps to keep uploaded Chroma embeddings synchronized with `documents` table metadata.
