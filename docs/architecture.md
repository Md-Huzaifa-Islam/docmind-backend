# Architecture

## Components

| Component | Where | Role |
|---|---|---|
| API | `docmind/api` (FastAPI, uvicorn) | Auth, knowledge bases, documents, chat (SSE), public widget API, evals, analytics |
| Worker | `docmind/workers` (Celery) | Ingestion steps and eval runs |
| Postgres 16 + pgvector | compose `postgres` | All data; `chunks.embedding` (HNSW, cosine) and `chunks.tsv` (generated, GIN) |
| Redis 7 | compose `redis` | Celery broker, rate-limit counters, starter-question cache |
| Upload volume | `/data/uploads` | Original files, shared by API and worker |
| Web + widget | `docmind-frontend` | Next.js app; proxies `/api/v1` to the API; serves `/widget.js` |

One Docker image runs either role (`api` applies migrations first, `worker` runs Celery).

## Data model

`Organization → User`, `Organization → KnowledgeBase(slug, public_key, settings)`.
`KnowledgeBase → Document → DocumentText (raw pages, cleaned text, blocks) → Chunk`.
`KnowledgeBase → Conversation → Message (citations, confidence, retrieval_debug) → Feedback`.
`KnowledgeBase → EvalSet → EvalItem`, `EvalSet → EvalRun (config snapshot, metrics) → EvalResult`.

Every query is scoped by organization (management routes) or by the KB's public key
(widget routes).

## Ingestion

Celery chain `parse → clean → chunk → embed → index` (`docmind/ingestion/pipeline.py`).

- Each document has a `run_id`; a step only runs if the document is still on that run and
  in the previous step's status (or its own, for redelivered tasks). Re-uploads therefore
  supersede older runs safely, and every step is idempotent.
- Intermediate results live in Postgres, so a failed document retries **from the step that
  failed** (`POST /documents/:id/retry`).
- New chunks are inserted inactive; `index` deletes the old generation and activates the new
  one in one transaction, so search never sees a half-processed document.
- sha256 content hash: identical uploads are skipped; a different file with the same name
  replaces the document; re-adding an unchanged URL keeps its chunks.
- Chunking: blocks (headings, paragraphs) with character offsets → sections by heading path
  and PDF page → sentence units → greedy packing to 500 tokens, sentence-aligned overlap up
  to 80 tokens. `text[char_start:char_end] == chunk.text` always holds, which is what the
  source viewer highlights.
- URLs are SSRF-guarded (public IPs only, re-checked on every redirect, size and time caps).

## Retrieval and answering

1. Follow-ups are rewritten into a standalone query (LLM; the mock passes through).
2. Vector top-20 (HNSW with `iterative_scan` so the KB filter can't starve results) and
   full-text top-20 (OR query of content words, `ts_rank_cd`) are fused with Reciprocal Rank
   Fusion (k = 60); an optional reranker hook; cut to the KB's top-k.
3. Gate 1: best cosine similarity below the KB threshold → fallback, no LLM call.
4. Excerpts are packed into the context budget (3,000 tokens) and sent with the grounded
   prompt; tokens stream to the client as SSE `delta` events.
5. Citation validator → Gate 2 (no valid citation → fallback) → confidence → stored message
   → SSE `done` with the validated answer, which replaces the streamed text.

## Evaluation harness

`docmind/eval`: sets and items (CRUD, CSV, generated candidates), runs on the worker with a
config snapshot (top-k, hybrid, threshold, providers, prompt version), per-item results and
aggregate metrics; LLM-as-judge with a real provider, deterministic heuristics with the mock.
`python -m docmind.eval run` runs synchronously and writes `docs/eval-report.md`.

## Security notes

- Session: HS256 JWT in an httpOnly SameSite=Lax cookie (or bearer). Cookie-authenticated
  writes require `X-Requested-With` (CSRF). Login is rate limited per IP + email.
- Admin-only: documents, settings, evals, analytics. Members can chat.
- Widget routes: no cookies, CORS limited to `WIDGET_ALLOWED_ORIGINS` and the KB's
  `allowedOrigins`, 20 requests/min/IP, anonymous conversations bound to a random `anonId`,
  no debug data and no file downloads.
- Uploaded files are type-checked by extension and magic bytes and stored outside the web root.

## Scaling notes

- API and worker scale horizontally (`docker compose up --scale worker=N`); rate limits live
  in Redis so they hold across replicas.
- Embedding calls are batched (`EMBEDDING_BATCH_SIZE`); with OpenAI a 100-page PDF is a few
  batch requests. Not measured here because it needs an API key (owner TODO).
- Analytics are computed in SQL on request; at large volume they would move to rollups.
