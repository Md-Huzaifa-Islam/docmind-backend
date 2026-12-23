# Decisions

One line per decision, with the reason.

## Layout & tooling
- Frontend and backend are separate repositories that share no code (owner's layout). This repo holds the FastAPI API, the Celery worker, the eval harness and CLI, the seed script and the seed docs. The spec's `widget/` lives in the frontend repo (it is a browser bundle served by the web app).
- The spec is at `requirements/PROJECT_REQUIREMENTS.md` (owner's layout).
- The Python package is `docmind` (subpackages `api`, `core`, `db`, `ingestion`, `retrieval`, `llm`, `answering`, `eval`, `workers`, `seed`) instead of `app/`, so the spec's CLI `python -m docmind.eval run …` works literally.
- Dependencies and the Python version (3.12, as the spec fixes) are managed with `uv` and a committed `uv.lock`; the Docker image installs from the lock.
- Sync SQLAlchemy 2 + psycopg 3 everywhere (API runs sync endpoints in FastAPI's thread pool). Celery tasks, the CLI and the API then share the same session code; there is no async/sync duplication.
- Compose host ports default to Postgres 5435 / Redis 6381 / API 8000 so they don't clash with the other portfolio projects. The compose file creates the `docmind-net` network the frontend joins.

## Data
- `Document.text` keeps the cleaned full text (in a separate `document_texts` table so list queries stay light). Chunk `char_start/char_end` index into it, so the source viewer can highlight the exact passage with surrounding context for every file type.
- Re-uploading a file with the same sha256 in the same knowledge base is skipped (the existing document is returned with `skipped: true`). Uploading a different file with the same name replaces that document: it is re-processed and its chunks are swapped atomically.
- Chunks are written inactive and switched on by the `index` step in one transaction that also deletes the previous generation, so search never sees a half-processed document.
- `chunks.tsv` is a generated column (`to_tsvector('english', heading_path || text)`), so the full-text index can never drift from the text.
- The embedding dimension comes from `EMBEDDING_DIM` (384 for the mock, 1536 for `text-embedding-3-small`); the initial migration reads it, and switching providers means a new database or a re-embed migration (documented).
- Knowledge bases get a `slug` (seed: `demo`) so the CLI can say `--kb demo`.

## Ingestion
- Tokens are counted with a deterministic regex word-piece estimator instead of `tiktoken`, because tiktoken downloads its BPE files at runtime and the stack must work offline. It is within a few percent of cl100k on English prose; budgets are approximate by design.
- PDFs are parsed with `pypdf` page by page; page boundaries are chunk boundaries so every chunk has one `page_number`. PDF headings are detected heuristically (short line, no final punctuation, followed by body text).
- URL ingestion is SSRF-guarded (http/https only, every resolved IP must be public, redirects re-checked, 10 s timeout, 5 MB cap). Sitemaps are capped at 50 pages.
- Pipeline intermediate results (raw text, cleaned text, chunks) are stored in Postgres rather than passed through Redis, so each step is retryable on its own and large documents don't bloat the broker.

## Google Drive connector (2026-12-23)
- One Drive connection per knowledge base, owned by an admin; the KB syncs chosen folders ("roots") recursively. Per-file picking was left out: folders are how teams organise documentation, and a folder sync picks up new files without anyone coming back.
- Scope `drive.readonly`, not `drive.file`: `drive.file` only sees files the user opened with the app (it would need Google's Picker for every file), so it can't follow a folder. `drive.readonly` is a restricted scope; the README says what that means for verification.
- OAuth is the authorization-code flow with PKCE. `state` is a short-lived JWT bound to the KB and the admin who started it, and the PKCE verifier sits in Redis under a single-use nonce, so a callback can't be replayed or completed by another user. The callback goes through the web origin (`/api/v1` is proxied), so the session cookie authenticates it.
- Refresh tokens are encrypted with AES-256-GCM under `DRIVE_TOKEN_KEY` (production refuses the dev key with the Google provider). Disconnect revokes the grant at Google and deletes the KB's Drive documents.
- Sync is a full listing diff keyed by Drive file id + `version`, not the Changes API. A KB has at most `DRIVE_MAX_FILES` (500) files, so a listing is a handful of calls, and the diff naturally catches deletes, trashing and moves out of the folder, which the Changes API reports only per file and needs a page token per drive. Unchanged files cost nothing beyond the listing.
- A file whose listing failed keeps its documents (a Drive outage doesn't empty the KB). A revoked grant marks the connection `needs_reconnect`; documents stay searchable until the admin reconnects or disconnects.
- Google Docs are exported as Markdown, so their headings become heading paths in citations; Slides as plain text. Sheets are skipped: a spreadsheet chunked as prose answers badly, and it deserves its own table-aware ingestion.
- A file with the same bytes as an existing document is skipped (the KB keeps one copy, as with uploads). Re-ingestion reuses the pipeline and its atomic chunk-generation swap, so answers never see a half-indexed file.
- Syncs run in the Celery worker; the worker also runs beat (`--beat`) for the periodic sync, and a Redis lock per KB keeps two syncs from overlapping. One beat is enough for this single-worker deployment.
- `DRIVE_PROVIDER=mock` serves a fixture drive (Google Docs, a PDF, a DOCX, a Sheet, an image, nested and confidential folders), so the demo and the tests need no Google account.

## Retrieval & answering
- The refusal threshold uses the best cosine similarity among the retrieved chunks (not the RRF score, which only encodes rank). Defaults are per embedding provider and editable per knowledge base.
- Two refusal gates: (1) best similarity below the threshold → fallback without calling the LLM (saves cost and latency); (2) after generation, an answer with no valid citation → fallback. This is stricter than the spec's "no citations AND low score", and matches "every factual sentence must map to a chunk".
- The citation validator removes markers that point outside the retrieved set and drops answer sentences left with no valid citation; what it changed is stored in `retrievalDebug.validation`.
- Streaming: real providers stream raw tokens, and a final `done` event carries the validated answer, which replaces the streamed text in the UI. The mock answers instantly and streams the already-validated answer word by word.
- Mock LLM: extractive. It scores the sentences of the top chunks by content-word overlap with the question, takes the best 1–3 (at most one per chunk, in rank order), and cites each. It skips sentences that look like instructions aimed at an assistant (prompt-injection patterns), which mirrors the system prompt rule for real models.
- Mock query rewriting passes the question through (as the spec says); real providers rewrite follow-ups into standalone questions.
- The reranker interface exists with a no-op mock; no real reranker is wired (the spec makes it optional).
- Confidence = 0.6 × normalized best similarity + 0.4 × citation coverage; High ≥ 0.7, Medium ≥ 0.45, otherwise Low.
- Claude is called through the official `anthropic` SDK (default model `claude-opus-5-5`, `ANTHROPIC_MODEL` to change) with `output_config.effort: "low"` (grounded Q&A over a few excerpts is a short task; thinking can't be disabled on current models, low effort keeps time to first token down) and server-side refusal fallbacks (`fallbacks: "default"`), so a classifier decline is retried server-side instead of showing an empty answer. A remaining refusal is treated as NO_ANSWER → fallback text. OpenAI is called over HTTP (`/chat/completions`, streaming with usage, temperature 0).
- Prompt-injection hygiene: excerpts are wrapped in `<document>` tags whose closing tags are escaped inside document text, the system prompt says to ignore instructions inside documents, and a heuristic detector flags suspicious chunks in the retrieval debug (and the mock never quotes them).
- Context budget: excerpts are added in rank order until `MAX_CONTEXT_TOKENS` (3,000) is used; the first excerpt is truncated if it alone is too large; left-out chunk ids are recorded in the debug.
- Citations are stored with document title, heading path and page next to the chunk id, so chat history renders chips without extra requests; `GET /chunks/:id` returns the passage plus its page (PDF) or section (other files) with highlight offsets. A citation to a chunk replaced by a newer upload returns 404 with a readable message.
- Chat streams SSE events `meta` → `retrieval` (debug) → `delta`… → `done` (stored message) or `error`. The streaming generator opens its own DB session instead of reusing the request-scoped one.
- Starter questions: the most frequent section headings turned into questions (mock); with a real LLM the headings are rewritten into natural questions and cached in Redis for an hour.

## Evaluation
- Correctness for refused answerable questions is 0; refusal accuracy is measured on the out-of-scope questions only, and false refusals (answerable → fallback) are reported separately so a bot can't score well by refusing everything.
- Faithfulness (mock) = share of answer sentences whose content terms are ≥ 60% present in the chunks that sentence cites. With a real LLM, both correctness (rubric 0 / 0.5 / 1) and faithfulness (per-sentence verdicts) are LLM-judged; a judge failure falls back to the heuristic for that item and is logged.
- hit@k counts an answerable item as a hit when any retrieved chunk (top-k after fusion) belongs to the expected document; items without an expected document are excluded from hit@k.
- A run snapshots its configuration (top-k, hybrid, threshold, providers, models, prompt version, judge) so runs stay comparable after settings change. Overrides (top-k, hybrid, threshold) are per run; only one run per set may be in progress.
- Runs execute on the Celery worker; the CLI runs synchronously in-process against the same database and writes the markdown report.
- Cost is estimated from token usage and a small list-price table in `docmind/eval/metrics.py` (mock = $0).

## Widget API & analytics
- Backend phases 9 (public widget API) and analytics, and the seed (phase 10), are built before the frontend: the repos are separate, and the UI is then built and tested against real data.
- Public widget routes are anonymous and keyed by the KB's public key. The widget sends a random `anonId` (kept in the visitor's localStorage); only that id can continue a conversation or rate its answers. No retrieval debug and no file downloads are exposed publicly (the source passage is shown instead).
- Widget CORS is handled by a dedicated middleware for `/api/v1/public/*` (any origin in `WIDGET_ALLOWED_ORIGINS`, `*` by default, never with credentials); a KB's `allowedOrigins` is also enforced server-side against the `Origin` header. All other routes keep the credentialed allowlist.
- Widget chat is limited to `PUBLIC_RATE_LIMIT_PER_MINUTE` (20) per IP per KB with a Redis fixed window; uvicorn trusts `X-Forwarded-For` so the client IP survives the Next.js proxy.
- Analytics are computed in SQL on request (no rollup tables): at portfolio scale this is milliseconds, and it keeps numbers exact. The content-gap list groups refused/low-confidence answers by their (case-insensitive) question.

## Seed
- The 16 Northwind documents (13 markdown, 3 PDF) live as Python data in `docmind/seed/content.py`; `python -m docmind.seed` writes them to `seed-docs/` (committed so they can be browsed and uploaded by hand) and ingests them through the same pipeline steps the worker runs. PDFs put one section per page and use fixed metadata dates so their bytes, and content hashes, are stable between runs. If `seed-docs/` is read-only (compose mounts it read-only) and differs, the seed writes to a temp dir instead.
- The seed resets the demo KB every time (documents, conversations, eval sets), so the demo is reproducible.
- One seeded document (`reseller-partner-notes.md`) contains a planted prompt-injection paragraph, so the demo shows it being flagged in the debug panel and ignored in answers.
- The 60 historical conversations are real pipeline answers to a fixed list of questions (including deliberate content gaps); only their timestamps are spread over the last 30 days, and feedback is assigned with a seeded RNG.
- Two eval runs are seeded (top-k 3 vector-only baseline, and the default top-k 6 hybrid) so the dashboard and comparison have data.
- Mock model tuning came from the eval report, with general rules rather than per-question fixes: question terms are IDF-weighted over the retrieved excerpts (a word found in every excerpt, like the company name, carries little weight), question-only words ("often", "many", "take") are stop words, and a second sentence is added only when it scores ≥ 80% of the best one. This took the seed set from 48% to 69% correctness and from 80% to 100% refusal accuracy.
