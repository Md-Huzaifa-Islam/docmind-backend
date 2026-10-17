# Progress

## Phase 1 — Scaffold (2026-10-17)
- Done: `docmind` package (FastAPI app factory, settings, JSON logs with request ids, `{"error": {...}}` format, `/health`, `/ready` checking Postgres + Redis, OpenAPI at `/docs`), Celery app with a readiness file for the container healthcheck, uv-managed Python 3.12 deps with a lockfile, Dockerfile (one image, `api`/`worker` roles; the API applies migrations on start), compose (pgvector pg16, Redis 7, api, worker) on `docmind-net`, Makefile, `.env.example`, CI (ruff, mypy strict, pytest with Postgres + Redis services, Docker build).
- Verified: ruff + mypy clean, 4 tests; `docker compose up --wait` → all four services healthy, `/ready` reports database and redis up.
- Next: Phase 2 — models, migrations (HNSW + GIN), auth, KB CRUD, seed skeleton.

## Phase 2 — Models, migrations, auth (2026-10-17)
- Done: SQLAlchemy models for spec §5 (plus `document_texts`, `Chunk.active` generations, `Document.failed_step/timings`, `KnowledgeBase.slug`), initial Alembic migration with `CREATE EXTENSION vector`, HNSW (`vector_cosine_ops`) on embeddings, GIN on the generated `tsv` column, `(kb_id, active)` index, embedding dimension from `EMBEDDING_DIM`; auth (login → bearer token + httpOnly cookie, CSRF header for cookie writes, per-IP+email login rate limit, timing-safe unknown-email path, logout, `/me`); KB CRUD with org scoping, slug, public key rotation, typed per-KB settings with partial updates; seed skeleton (Northwind org, admin + member, `demo` KB with fixed widget key).
- Verified: 13 tests (auth, CSRF, roles, KB CRUD/settings validation, cross-org 404s); migration upgrade → downgrade → upgrade round trip; in Docker the API migrates on start, seed + login work.
- Next: Phase 3 — parsers, chunker, embedding providers, Celery pipeline.
