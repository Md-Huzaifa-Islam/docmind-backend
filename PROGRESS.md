# Progress

## Phase 1 — Scaffold (2026-10-17)
- Done: `docmind` package (FastAPI app factory, settings, JSON logs with request ids, `{"error": {...}}` format, `/health`, `/ready` checking Postgres + Redis, OpenAPI at `/docs`), Celery app with a readiness file for the container healthcheck, uv-managed Python 3.12 deps with a lockfile, Dockerfile (one image, `api`/`worker` roles; the API applies migrations on start), compose (pgvector pg16, Redis 7, api, worker) on `docmind-net`, Makefile, `.env.example`, CI (ruff, mypy strict, pytest with Postgres + Redis services, Docker build).
- Verified: ruff + mypy clean, 4 tests; `docker compose up --wait` → all four services healthy, `/ready` reports database and redis up.
- Next: Phase 2 — models, migrations (HNSW + GIN), auth, KB CRUD, seed skeleton.

## Phase 2 — Models, migrations, auth (2026-10-17)
- Done: SQLAlchemy models for spec §5 (plus `document_texts`, `Chunk.active` generations, `Document.failed_step/timings`, `KnowledgeBase.slug`), initial Alembic migration with `CREATE EXTENSION vector`, HNSW (`vector_cosine_ops`) on embeddings, GIN on the generated `tsv` column, `(kb_id, active)` index, embedding dimension from `EMBEDDING_DIM`; auth (login → bearer token + httpOnly cookie, CSRF header for cookie writes, per-IP+email login rate limit, timing-safe unknown-email path, logout, `/me`); KB CRUD with org scoping, slug, public key rotation, typed per-KB settings with partial updates; seed skeleton (Northwind org, admin + member, `demo` KB with fixed widget key).
- Verified: 13 tests (auth, CSRF, roles, KB CRUD/settings validation, cross-org 404s); migration upgrade → downgrade → upgrade round trip; in Docker the API migrates on start, seed + login work.
- Next: Phase 3 — parsers, chunker, embedding providers, Celery pipeline.

## Phase 3 — Ingestion pipeline (2026-10-17)
- Done: parsers (pypdf per page, python-docx with heading styles and tables, markdown, text, trafilatura HTML → markdown), magic-byte checks, cleaner (NFKC, markdown inline cleanup, PDF header/footer and page-number removal, de-hyphenation, wrapped-line joining, heading detection), structure-aware chunker (sections by heading path + page, sentence units, 500-token target, sentence-aligned overlap ≤ 80 tokens, exact char offsets), regex token estimator, mock hashed bag-of-words embeddings (384-d, deterministic) and OpenAI embeddings (batched, retry on 429/5xx), SSRF-guarded URL fetcher with redirect re-checks and sitemap/sitemap-index expansion (≤ 50), Celery chain parse → clean → chunk → embed → index with per-step status and timings, run ids (superseded runs are no-ops), retry from the failed step, inactive → active chunk generations swapped atomically, sha256 skip, replace-by-filename, delete (chunks cascade, file removed), upload limits (20 MB, 20 files, types).
- Verified: 34 tests (chunker boundaries/overlap/offsets/PDF pages/hyphenation; pipeline end to end for MD, PDF, DOCX, URL + sitemap from a local HTTP server; hash skip; replacement swaps chunks; embed failure → FAILED at `embed` → retry → READY; corrupt PDF error; SSRF blocks loopback/metadata/file URLs; org scoping and roles). In Docker, an upload goes through all five Celery tasks on the real worker in ~25 ms.
- Next: Phase 4 — hybrid retrieval with RRF and query rewriting.

## Phase 4 — Retrieval (2026-10-17)
- Done: `retrieve()` — query embedding, pgvector cosine top-20 over active chunks of one KB (HNSW with `hnsw.iterative_scan = relaxed_order` so the KB filter can't starve results, `ef_search = 100`), full-text top-20 with an OR tsquery of content words ranked by `ts_rank_cd`, Reciprocal Rank Fusion (k = 60, stable ties), reranker interface with a no-op default, top-k cut, per-chunk debug (similarity, vector rank, FTS rank/score, RRF score) and stage timings. Hybrid off = vector only. Per-KB `topK`/`threshold`/`hybrid` settings already exist (phase 2).
- Verified: 43 tests (RRF math and tie order, tsquery sanitising, relevant chunk first, exact error code found via FTS, vector-only mode, top-k, cross-org isolation, inactive chunks never returned).
- Note: query rewriting is an `LlmProvider` method, so it ships with the providers in phase 5.
- Next: Phase 5 — grounded answering, citation validator, confidence, fallback, SSE chat.
