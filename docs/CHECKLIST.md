# DocMind Backend — Checklist

Spec: `requirements/PROJECT_REQUIREMENTS.md`. This repo holds the FastAPI API, the Celery
ingestion worker, the eval harness + CLI, seed docs and seed script. Companion repo:
`docmind-frontend` (Next.js app + embeddable widget).
Legend: `[ ]` pending · `[~]` in progress · `[x]` done & verified · `[!]` blocked.

### Phase 1 — Scaffold
- [x] FastAPI app, settings, error format, request ids, `/health` + `/ready` (DB + Redis), OpenAPI at `/docs`
- [x] Celery worker app + healthcheck
- [x] Dockerfile (uv, one image, api/worker roles), compose (pgvector pg16, redis, api, worker) on `docmind-net`
- [x] Makefile, `.env.example`, ruff, mypy, pytest, CI (lint, typecheck, tests with Postgres + Redis, Docker build)

### Phase 2 — Models, migrations, auth
- [x] SQLAlchemy models (spec §5) + Alembic migration (vector HNSW, GIN tsv, kb index)
- [x] Auth: `POST /auth/login` (cookie + bearer), `GET /me`, CSRF header for cookie writes
- [x] KB CRUD + settings, org scoping on every query
- [x] Seed skeleton (org, admin, KB)

### Phase 3 — Ingestion
- [x] Parsers: PDF, DOCX, MD, TXT, URL (trafilatura) + sitemap (≤ 50), SSRF guard
- [x] Cleaner, structure-aware chunker (500 / 80 overlap, page, heading path, offsets)
- [x] `EmbeddingProvider` (OpenAI, Mock 384-d hashed BoW), batching
- [x] Celery tasks parse → clean → chunk → embed → index with status; retry; delete removes chunks
- [x] Content-hash skip; upload limits (20 MB, types)
- [x] Tests: chunker boundaries/overlap/offsets, hash skip, pipeline end to end

### Phase 4 — Retrieval
- [x] Vector top-20 + FTS top-20 → RRF → optional rerank → top-k
- [x] Query rewrite (LLM; mock passthrough), per-KB settings (topK, threshold, hybrid)
- [x] Tests: RRF merge, hybrid on/off, KB isolation

### Phase 5 — Answering
- [x] `LlmProvider` (OpenAI, Anthropic, Mock extractive), grounded prompt with delimiters
- [x] Citation validator, two-gate fallback, confidence, context-token budget
- [x] Chat SSE endpoint, conversations, chunk endpoint, feedback
- [x] Prompt-injection test document + test
- [x] Tests: validator, fallback, chat citations point to real chunks, out-of-scope → fallback

### Phase 6 — Eval harness
- [x] Eval sets/items CRUD, CSV import, candidate generation (30, heuristic in mock)
- [x] Runs (Celery): hit@k, correctness, faithfulness, refusal accuracy, latency p50/p95, cost
- [x] Compare endpoint, CLI `python -m docmind.eval run --kb demo --set default` → `docs/eval-report.md`
- [x] Tests: metrics, runs, compare, CSV, generation, CLI report
- [x] Test: seed set (30 + 5) metrics within expected ranges (needs phase 10 seed)

### Phase 9 — Public widget API
- [x] `GET /public/:key/config`, `POST /public/:key/chat` (SSE), 20/min/IP limit, CORS config

### Analytics
- [x] Questions per day, low-confidence list, top cited docs, feedback ratio

### Phase 10 — Seed & docs
- [x] ~15 Northwind docs (markdown + PDF) written to `/seed-docs`, ingested
- [x] Eval set 30 + 5, completed runs, ~60 historical conversations
- [ ] README (pipeline diagram, hallucination prevention, eval table), architecture.md, portfolio.md

## Acceptance (spec §13, backend items)
- [ ] Full app and eval suite run with zero API keys
- [x] Out-of-scope questions get the fallback
- [x] `docs/eval-report.md` generated from the CLI
- [x] Injected-instruction document does not change behavior
- [ ] CI green, README complete
