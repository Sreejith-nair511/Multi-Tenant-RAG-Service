# Requirements — Multi-Tenant RAG Service

## Overview
A production-ready Retrieval-Augmented Generation (RAG) API that serves multiple isolated tenants from a single PostgreSQL database, using Row-Level Security (RLS) as the authoritative isolation boundary.

---

## Functional Requirements

### FR-1  Tenant Identity
- Every API request must carry an `X-Tenant-Id` header containing a valid UUID v4.
- Missing, empty, or malformed headers return `400 Bad Request` before any DB query executes.
- Unrecognised (but validly formatted) UUIDs return `401 Unauthorized`.

### FR-2  Document Ingestion  (`POST /ingest`)
- Accepts a JSON body with `title`, optional `source_uri`, and `content` (plain text).
- Splits content into overlapping chunks (configurable `chunk_size`, `chunk_overlap`).
- Embeds each chunk via the pluggable embedding interface.
- Persists a `documents` row and one `chunks` row per chunk, both carrying the caller's `tenant_id`.
- Returns `{ document_id, chunk_count }`.

### FR-3  Semantic Query  (`POST /query`)
- Accepts `{ "query": "...", "top_k": 5 }`.
- Embeds the query string.
- Retrieves the top-k chunks closest by cosine distance **within the caller's tenant** using `<=>`.
- Returns chunks with `id`, `content`, `distance`.
- Synthesises a grounded answer that cites only the returned chunk IDs.
- If no relevant chunks exist the answer must explicitly state that no information was found — it must not hallucinate.

### FR-4  Health Check  (`GET /health`)
- Returns `{ "status": "ok", "db": "ok" }` when the DB is reachable.
- Returns `{ "status": "degraded", "db": "error: <msg>" }` with HTTP 503 otherwise.

---

## Security Requirements

### SR-1  Database-Level Isolation
- All tenant data queries run as `rag_app` (non-superuser).
- Tables `documents` and `chunks` carry `FORCE ROW LEVEL SECURITY`.
- `set_config('app.tenant_id', <uuid>, true)` is called at the start of every transaction.

### SR-2  Fail-Closed
- If `app.tenant_id` is not set when a query reaches the DB, RLS evaluates to `false` (NULLIF guard) and the query returns zero rows / raises an error.
- Application code must never catch and swallow this class of error silently.

### SR-3  No Superuser in Data Path
- `DATABASE_URL` must reference credentials for `rag_app`, not `postgres`.
- Migrations run separately as the owner role.

---

## Non-Functional Requirements

### NFR-1  Reproducible Local Run
Exact commands documented in `ARCHITECTURE.md`:
```
docker compose up -d
# wait for health → green
uvicorn app.main:app --reload
pytest -q tests/
```

### NFR-2  Pluggable Embedding
- Default: deterministic offline stub (repeatable unit tests, zero API cost).
- Swap-in: set `EMBEDDING_PROVIDER=openai` + `OPENAI_API_KEY` env vars to use `text-embedding-3-small` (1536 dims).

### NFR-3  Observability
- Structured log lines (JSON) for every ingest and query request including `tenant_id` (last 8 chars only), latency, and chunk count.

---

## Acceptance Criteria

| ID | Criterion |
|----|-----------|
| AC-1 | Missing `X-Tenant-Id` → `400` before DB touch |
| AC-2 | Invalid UUID `X-Tenant-Id` → `400` |
| AC-3 | Tenant B query on Tenant A content → `chunks: []`, `answer` abstains |
| AC-4 | Tenant A query on own content → returns ≥ 1 matching chunk |
| AC-5 | `/health` returns `200` when Postgres is up |
| AC-6 | All `pytest` tests pass in CI against docker-compose DB |
