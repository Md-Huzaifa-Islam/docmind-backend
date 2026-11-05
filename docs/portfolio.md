# DocMind — portfolio material

Everything here is real and measured except the items marked **TODO (owner)**, which need
accounts, keys or recordings and are filled in later.

## Upwork title

DocMind: RAG AI Assistant with Citations & Evaluation | FastAPI, pgvector, Next.js, OpenAI/Claude

## Live demo

**https://docmind.huzaifaswe.com** (password `Demo1234!` for every account): `admin@docmind.dev`, `agent@docmind.dev`.

Runs on the owner's VPS with seeded demo data and mock providers (no real SMS, email, payments or LLM calls).

## Case study

**Problem.** Companies want AI support bots, but generic chatbots invent answers and nobody
can measure their quality.

**Approach.** Hybrid retrieval (pgvector + Postgres full-text search, merged with Reciprocal
Rank Fusion), answers restricted to retrieved context with server-validated citations, a
similarity threshold plus a "no valid citation" gate that return a safe fallback instead of a
guess, prompt-injection hygiene, and a built-in evaluation harness with run-to-run comparison.
Every citation opens the exact passage, highlighted, in the original page or section; an
embeddable widget brings the same answers to any website.

**Result.** On a 35-question benchmark over a 16-document help center (30 answerable +
5 out-of-scope), with the zero-key mock providers: **100% retrieval hit@6, 68.8% answer
correctness (token F1), 100% faithfulness, 100% correct refusals on out-of-scope questions**,
p95 latency 12 ms. A planted prompt-injection document is retrieved, flagged and never
followed. Every answer is traceable to its source passage. Source:
[`eval-report.md`](eval-report.md) (2026-10-18).

> With real providers, re-run `make eval` and replace the numbers above (TODO, owner).

## Loom script (80 s)

1. Sources: upload PDFs → five-step pipeline status → chunk counts.
2. Chat: ask "How do I verify a webhook signature?" → streamed answer with a citation chip.
3. Click the citation → the passage highlighted in its section ("Open PDF at page N" for PDFs).
4. Ask "Who is the CEO of Northwind?" → fallback with "Contact support".
5. Debug toggle: vector/FTS ranks, RRF, the flagged injection chunk.
6. Evals: run history, compare baseline vs. default, drill into a question.
7. `/widget-demo`: the same answers in the embedded widget.

## Screenshots (real, from the seeded demo)

In the frontend repo, `docs/screenshots/`: `chat-citation.jpg`, `evals.jpg`, `analytics.jpg`, `widget.jpg`.

## TODO (owner)

| Item | Where it goes | Status |
|---|---|---|
| Live demo URL | here | Done (2026-11-06): https://docmind.huzaifaswe.com |
| Hero GIF: cited answer → highlighted source | `docmind-frontend/docs/hero.gif`, top of both READMEs | TODO (owner) |
| Loom video URL | here + Upwork | TODO (owner) |
| OpenAI and/or Anthropic API key | backend `.env`: `LLM_PROVIDER` + `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` (mock used until then) | TODO (owner) |
| OpenAI embeddings (optional) | backend `.env`: `EMBEDDING_PROVIDER=openai`, `EMBEDDING_DIM=1536`, fresh DB volume, `make seed` | TODO (owner) |
| Eval numbers with real providers | `make eval` → update the Result paragraph above and the README table | TODO (owner) |
| 100-page PDF ingest time with real embeddings (spec: < 60 s) | measure with a real key and record here | TODO (owner) |
| Frontend CI e2e on private repos | frontend repo: secret `BACKEND_REPO_TOKEN` + variable `E2E_WITH_TOKEN=true` | TODO (owner) |
| Repo visibility (public for the portfolio) | GitHub settings, both repos | TODO (owner) |
