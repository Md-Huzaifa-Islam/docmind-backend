# DocMind: RAG Knowledge Assistant with Citations & Evals
> Build spec and PRD. Place this file in an empty repo as `SPEC.md`.

---

## 0. Prompts

### Master Prompt (paste into Claude Code)
```
You are a senior AI/full-stack engineer. Read SPEC.md in this repository completely before writing any code.

Build the entire DocMind project exactly as specified, following the phases in section 12 (Build Plan) in order.

Rules:
- Do not ask me questions. When something is ambiguous, choose the simplest production-sensible option and record it in DECISIONS.md.
- After each phase: install, lint (ruff + eslint), typecheck (mypy + tsc), tests (pytest + vitest). Fix all failures before moving on. Append to PROGRESS.md.
- LLM and embedding calls go through provider interfaces. The default "mock" providers must be deterministic (hash-based embeddings, extractive answering from retrieved chunks) so the whole app, including the eval suite, runs with `docker compose up` and zero API keys.
- Citations are mandatory. Every factual sentence in an answer must map to a retrieved chunk id, and the backend must validate this.
- The evaluation harness (section 4.5) is a core feature, not an extra.
- Never commit secrets. Provide a documented .env.example.
- Finish with every item in section 13 and the README in section 14.

Start now with Phase 1.
```

### Resume Prompt
```
Read SPEC.md, PROGRESS.md and DECISIONS.md. Continue from the next unfinished phase in section 12 with the same rules.
```

---

## 1. Product Overview
**One-liner:** Upload your company docs and get an assistant that answers with exact, clickable citations. It says "I don't know" instead of guessing, and its quality is measured by a built-in evaluation dashboard.

**Portfolio story:** "Most RAG chatbots are demos that hallucinate. DocMind is built like a product: grounded answers, source citations, a confidence threshold, and measured accuracy."

## 2. Tech Stack (fixed)
- **Backend:** Python 3.12, **FastAPI**, SQLAlchemy 2 + Alembic, Pydantic v2
- **Workers:** Celery + Redis (ingestion pipeline)
- **DB:** PostgreSQL 16 + **pgvector** (HNSW index). Postgres full-text search (tsvector) for hybrid retrieval.
- **Parsing:** pypdf / pdfplumber for PDF, python-docx, markdown, trafilatura for URLs, plain text
- **AI:**
  - `EmbeddingProvider` (OpenAI `text-embedding-3-small`, or Mock: deterministic hashed bag-of-words vectors, 384 dims).
  - `LlmProvider` (OpenAI, Anthropic, or Mock: extractive answer built from the top chunks with citations).
  - Optional reranker interface (mock = no-op).
- **Frontend:** Next.js 15, TypeScript, Tailwind, shadcn/ui. Streaming responses via SSE.
- **Widget:** embeddable chat widget (single JS file) for external websites
- **Infra:** Docker Compose (postgres, redis, api, worker, web), GitHub Actions CI

## 3. Users
- **Workspace admin:** creates knowledge bases, uploads sources, configures the bot, views analytics and evals.
- **End user:** chats in the app or the embedded widget (anonymous, rate-limited).

Light multi-tenancy: an `Organization` owns `KnowledgeBase`s. Every query is filtered by `knowledge_base_id`.

## 4. Features

### 4.1 Ingestion Pipeline
- Upload files (PDF, DOCX, MD, TXT; max 20 MB) or add URLs (single page or sitemap, max 50 pages).
- Pipeline steps, each a Celery task with status tracking: `parse → clean → chunk → embed → index`.
- Chunking is structure-aware: split on headings and paragraphs. Target 500 tokens with 80-token overlap. Keep `page_number`, `heading_path` and `char_start/char_end` for highlighting.
- A content hash (sha256) skips unchanged documents on re-upload. Deleting a document removes its chunks.
- The UI shows per-document status and chunk count. Errors are visible and retryable.

### 4.2 Retrieval
- **Hybrid search:** vector top-20 plus full-text top-20, merged with Reciprocal Rank Fusion. Then optional rerank, keeping the final top-k (default 6).
- Query rewriting for follow-up questions, using the conversation history to make a standalone question (LLM; the mock passes it through).
- Configurable per knowledge base: top-k, similarity threshold, hybrid on/off.

### 4.3 Grounded Answering
- The system prompt forces answers only from the provided context, with citation markers `[1]`, `[2]` mapping to chunk ids.
- **Citation validator:** parse markers; any marker not in the retrieved set is removed. If the answer has no valid citations and the best retrieval score is below threshold, respond with the configured fallback ("I couldn't find this in the documentation…") and an optional "contact support" handoff.
- **Confidence score** from retrieval scores plus citation coverage. Shown as High/Medium/Low.
- Streaming tokens to the UI. Citations are rendered as clickable chips that open the source viewer with the exact passage highlighted (PDF page + highlight, or text excerpt).
- Thumbs up/down feedback with an optional comment, stored per message.

### 4.4 Chat UX
- Conversations list, new chat and rename. Suggested starter questions generated per knowledge base (mock: built from the most frequent headings).
- **Embeddable widget:** `<script src=".../widget.js" data-kb="KEY">`. Floating button, chat panel, same citations. Customizable color, title and welcome message from settings.

### 4.5 Evaluation Harness (core feature)
- **Eval sets:** a list of `{question, expected_answer, expected_source_doc}`. Auto-generate 30 candidate Q&A pairs from the documents (LLM, or a heuristic in mock mode) and let the admin edit them. Also allow CSV import.
- **Eval run computes:**
  - **Retrieval hit@k:** expected source appears in the top-k.
  - **Answer correctness:** LLM-as-judge with a rubric (0/0.5/1); mock uses token-overlap F1.
  - **Faithfulness:** share of answer sentences supported by cited chunks (judge; mock uses overlap).
  - **Refusal accuracy** on out-of-scope questions (the set includes 5 unanswerable questions).
  - **Latency** p50/p95 and cost estimate.
- Eval runs dashboard: run history chart, per-question drill-down (question, retrieved chunks, answer, scores), and comparing two runs side by side (e.g. top-k 4 vs 8, hybrid on vs off).
- CLI: `python -m docmind.eval run --kb demo --set default`, which writes `docs/eval-report.md`.

### 4.6 Analytics
Questions per day, unanswered/low-confidence questions list (content-gap finder), top cited documents, feedback ratio.

## 5. Data Model
```
Organization(id, name) ; User(id, orgId, email, passwordHash, role)
KnowledgeBase(id, orgId, name, publicKey unique, settings jsonb[topK, threshold, hybrid, fallbackText, widgetTheme])
Document(id, kbId, title, sourceType enum[FILE,URL], uri, mime, contentHash, status enum, error, pageCount, createdAt)
Chunk(id, documentId, kbId, ordinal, text, tokenCount, pageNumber, headingPath, charStart, charEnd, embedding vector(384|1536), tsv tsvector)
  HNSW index on embedding, GIN on tsv, index(kbId)
Conversation(id, kbId, userId nullable, anonId nullable, title, createdAt)
Message(id, conversationId, role, content, citations jsonb[{marker, chunkId}], confidence, retrievalDebug jsonb, latencyMs, tokensIn, tokensOut, createdAt)
Feedback(id, messageId, rating int, comment)
EvalSet(id, kbId, name) ; EvalItem(id, setId, question, expectedAnswer, expectedDocumentId nullable, answerable bool)
EvalRun(id, setId, configSnapshot jsonb, status, metrics jsonb, createdAt)
EvalResult(id, runId, itemId, retrievedChunkIds, answer, hit bool, correctness float, faithfulness float, refusedCorrectly bool, latencyMs)
```
The embedding dimension is fixed per deployment from config. Migrations handle it.

## 6. API (FastAPI, `/api/v1`, OpenAPI at `/docs`)
- Auth: `POST /auth/login`, `GET /me`
- KB: CRUD `/kbs`, `PATCH /kbs/:id/settings`
- Docs: `POST /kbs/:id/documents` (multipart), `POST /kbs/:id/urls`, `GET /kbs/:id/documents`, `DELETE /documents/:id`, `POST /documents/:id/retry`, `GET /documents/:id/file`
- Chat: `POST /kbs/:id/chat` (SSE stream; body `{conversationId?, message}`), `GET /conversations`, `GET /conversations/:id`
- Public widget: `POST /public/:publicKey/chat` (rate-limited 20/min/IP, CORS configurable)
- Chunks: `GET /chunks/:id` (for the source viewer)
- Feedback: `POST /messages/:id/feedback`
- Evals: CRUD `/kbs/:id/eval-sets`, `POST /eval-sets/:id/generate`, `POST /eval-sets/:id/runs`, `GET /eval-runs/:id`, `GET /eval-runs/compare?a=&b=`
- Analytics: `GET /kbs/:id/analytics`

## 7. Pages
`/login`, `/kbs`, `/kbs/[id]/sources`, `/kbs/[id]/chat`, `/kbs/[id]/settings` (incl. widget snippet + live preview), `/kbs/[id]/evals`, `/kbs/[id]/evals/runs/[runId]`, `/kbs/[id]/analytics`, plus `/widget-demo` (a fake company website with the widget embedded).

**UI bar:**
- ChatGPT-quality chat UX: streaming, markdown rendering, citation chips, side-panel source viewer with highlight, confidence badge.
- A debug toggle shows the retrieved chunks and scores.

## 8. Non-Functional
- Time to first token under 1.5 s with real providers. Mock mode answers under 300 ms.
- Ingest a 100-page PDF in under 60 s with the real embedding provider (batching).
- Prompt-injection hygiene: document text is wrapped in delimiters, and instructions inside documents are ignored (state this in the system prompt). Include a test document containing a malicious instruction and assert it is not followed.
- Max context-token budget enforcement.

## 9. Seed / Demo Data
`make seed`:
- Org "Northwind Software", admin `admin@docmind.dev` / `Demo1234!`.
- KB **"Northwind Help Center"**: generate around 15 realistic markdown and PDF docs (pricing, refunds, API auth, SSO setup, integrations, troubleshooting, security/compliance), written by the seed script into `/seed-docs`, then ingested.
- A default eval set: 30 answerable + 5 unanswerable questions. One completed eval run so the dashboard has data.
- About 60 historical conversations for analytics.

## 10. Testing Requirements
- Unit: chunker (heading boundaries, overlap, offsets correct), RRF merge, citation validator (strips invented markers), fallback logic, content-hash skip.
- Integration: upload → pipeline → chunks searchable; chat returns valid citations pointing to real chunks; the out-of-scope question returns the fallback.
- Prompt-injection test document (section 8).
- Eval harness test: running on the seed set produces metrics within expected ranges in mock mode (deterministic).
- Playwright: upload doc → ask question → click citation → highlighted source visible.

## 11. Repo Structure
```
backend/ (app/api, app/core, app/ingestion, app/retrieval, app/llm, app/evals, app/workers, alembic, tests)
frontend/ (Next.js)
widget/ (vanilla TS → single bundled widget.js via esbuild)
seed-docs/  docs/architecture.md  docs/eval-report.md
docker-compose.yml  Makefile  .env.example  .github/workflows/ci.yml
```

## 12. Build Plan
1. Scaffold backend, frontend, widget, compose (pgvector image), Makefile, CI.
2. Models + Alembic migrations (vector + tsvector indexes), auth, seed skeleton.
3. Ingestion pipeline: parsers, chunker, provider interfaces + mocks, Celery tasks, plus tests.
4. Retrieval: hybrid + RRF + query rewrite, plus tests.
5. Answering: grounded prompt, streaming, citation validator, confidence, fallback, plus injection test.
6. Eval harness: sets, generation, metrics, runs, compare, CLI report, plus tests.
7. Frontend: sources page, chat with citations + source viewer, settings.
8. Frontend: evals dashboard, analytics.
9. Widget + `/widget-demo` page + public endpoint and rate limits.
10. Seed docs and data, Playwright, polish, README.

## 13. Acceptance Checklist
- [ ] Full app and eval suite run with zero API keys
- [ ] Every answer's citations open the exact highlighted passage
- [ ] Out-of-scope questions get the fallback, not a guess
- [ ] Eval dashboard shows hit@k, correctness, faithfulness, refusal accuracy and latency, plus a run comparison
- [ ] `docs/eval-report.md` generated from the CLI
- [ ] The injected-instruction test document does not change bot behavior
- [ ] The widget works on `/widget-demo`
- [ ] CI green. README complete.

## 14. Portfolio Deliverables
**README:** GIF of a cited answer with source highlight, mermaid pipeline diagram, a "How hallucinations are prevented" section, and an eval results table.

**Upwork title:** `DocMind: RAG AI Assistant with Citations & Evaluation | FastAPI, pgvector, Next.js, OpenAI/Claude`

**Case study:**
> **Problem:** Companies want AI support bots, but generic chatbots invent answers and nobody can measure their quality.
> **Approach:** Hybrid retrieval (pgvector + full-text with rank fusion), answers restricted to retrieved context with validated citations, a confidence threshold with a safe fallback, and a built-in evaluation harness.
> **Result:** __% retrieval hit@6, __% answer correctness, __% correct refusals on out-of-scope questions across a 35-question benchmark. Every answer is traceable to its source passage.

**Loom script (80 s):** upload PDFs → pipeline status → ask a question → streamed answer with citations → click citation → highlighted page → ask an out-of-scope question → fallback → evals page → compare two runs → widget on the demo website.
