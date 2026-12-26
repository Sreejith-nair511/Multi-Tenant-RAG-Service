# Multi-Tenant RAG Service

A production-ready Retrieval-Augmented Generation (RAG) API where multiple tenants share one PostgreSQL database, isolated at the database engine level using Row-Level Security (RLS). No tenant can read another tenant's data — not through a bug, not through SQL injection, not through a forgotten WHERE clause.

---

## What it does

Tenants send documents to `/ingest`. The service splits them into chunks, embeds each chunk as a 1536-dimensional vector, and stores them in PostgreSQL. When a tenant sends a question to `/query`, the service finds the most semantically similar chunks using cosine distance and returns a grounded answer that cites only the retrieved chunk IDs.

Every read and write is scoped to exactly one tenant. The database enforces this, not the application.

---

## Repository layout

```
rag-service/
├── app/
│   ├── db.py          connection pool + tenant-scoped transaction helper
│   ├── rag.py         embedder, chunker, retriever, answer synthesis
│   └── main.py        FastAPI app — middleware + 3 endpoints
├── db/
│   └── init/
│       └── 01_schema_rls.sql   schema, RLS policies, indexes, seed tenants
├── docs/
│   ├── hooks/
│   │   └── test-on-save.json   auto-run pytest on file save
│   ├── specs/
│   │   ├── requirements.md     functional + security + acceptance criteria
│   │   ├── design.md           architecture diagrams + component contracts
│   │   └── tasks.md            phased implementation task list
│   └── steering/
│       └── rls-security.md     team rules — RLS, pooling, mandatory tests
├── tests/
│   └── test_tenant_isolation.py   integration + unit tests
├── ui/
│   └── index.html     browser-based test console (no framework)
├── docker-compose.yml
├── pyproject.toml
├── .env.example
├── ARCHITECTURE.md    deep-dive: RLS vs app-level filtering, pooling, EXPLAIN
└── LEARNING.md        concept guide, annotated walkthrough, exercises
```

---

## Tech stack

| Layer | Technology | Why |
|---|---|---|
| API framework | [FastAPI](https://fastapi.tiangolo.com) 0.111+ | Async-first, automatic OpenAPI docs, Pydantic validation at the boundary |
| Database driver | [asyncpg](https://github.com/MagicStack/asyncpg) 0.29+ | Fastest Python PostgreSQL driver; native async; custom type codecs for pgvector |
| Database | PostgreSQL 16 | Row-Level Security, GUC transaction-local settings, mature ACID semantics |
| Vector search | [pgvector](https://github.com/pgvector/pgvector) | HNSW index for sub-millisecond approximate nearest-neighbour search inside Postgres — no separate vector DB required |
| Data validation | [Pydantic](https://docs.pydantic.dev) v2 | Input validation, serialization, and OpenAPI schema generation |
| Container | Docker + docker-compose | `pgvector/pgvector:pg16` official image; schema auto-initialised on first boot |
| Testing | pytest + pytest-asyncio + httpx | Async test support; ASGI transport for in-process integration tests |
| Python | 3.11+ | `asynccontextmanager`, `match`, union type hints (`X | Y`) |

---

## How the security works

### The problem with app-level filtering

The naive approach adds `WHERE tenant_id = ?` to every query. That breaks in any of these situations:

- A developer writes a new query and forgets the clause.
- An ORM generates a subquery that strips the predicate.
- A SQL injection modifies the WHERE condition.
- An admin script queries the table without realising it needs the filter.

Each of these silently exposes every tenant's data.

### What RLS does instead

PostgreSQL Row-Level Security rewrites every query at the engine level, before returning rows, regardless of how the SQL was constructed:

```sql
-- You write:
SELECT * FROM chunks ORDER BY embedding <=> $1 LIMIT 5;

-- PostgreSQL executes:
SELECT * FROM chunks
WHERE tenant_id = current_setting('app.tenant_id', true)::uuid
ORDER BY embedding <=> $1 LIMIT 5;
```

The rewrite cannot be removed by application code. Even if a developer writes the most permissive possible query, the engine applies the policy.

### The NULLIF fail-closed guard

The RLS policy uses this expression:

```sql
tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
```

If the application forgets to set `app.tenant_id` before querying:
1. `current_setting` returns `''` (the `true` flag suppresses an error).
2. `NULLIF('', '')` returns `NULL`.
3. `tenant_id = NULL` evaluates to `NULL`, not `true`.
4. The row is blocked.

The worst case is **zero rows returned**, never cross-tenant data.

### Transaction-local context

```python
# In app/db.py — inside every request transaction:
await conn.execute(
    "SELECT set_config('app.tenant_id', $1, true)",
    str(tenant_id),
)
```

The third argument `true` makes this transaction-local (`SET LOCAL`). PostgreSQL resets it at `COMMIT` or `ROLLBACK` automatically. A pooled connection can never carry a stale tenant ID into the next request.

### FORCE ROW LEVEL SECURITY

```sql
ALTER TABLE chunks FORCE ROW LEVEL SECURITY;
```

By default the table owner bypasses RLS. `FORCE ROW LEVEL SECURITY` removes that bypass. Combined with the application connecting as `rag_app` (a non-superuser role), no connection in the data path can skip the policy.

---

## Endpoints

### `GET /health`

No authentication required.

```json
{ "status": "ok", "db": "ok" }
```

Returns `503` with `"status": "degraded"` if PostgreSQL is unreachable.

---

### `POST /ingest`

Header: `X-Tenant-Id: <uuid>`

```json
{
  "title": "RLS Guide",
  "content": "Long document text...",
  "source_uri": "https://example.com/doc",
  "chunk_size": 512,
  "chunk_overlap": 64
}
```

Response:

```json
{ "document_id": "...", "chunk_count": 7 }
```

The service splits `content` into overlapping character windows, embeds each chunk, and bulk-inserts everything in a single tenant-scoped transaction.

---

### `POST /query`

Header: `X-Tenant-Id: <uuid>`

```json
{ "query": "How does RLS prevent cross-tenant leakage?", "top_k": 5 }
```

Response:

```json
{
  "chunks": [
    { "id": "...", "content": "...", "distance": 0.1234 }
  ],
  "answer": "Based on 3 retrieved chunk(s):\n[1] Chunk abc12345… ..."
}
```

The answer references only the returned chunk IDs. If no chunks match, the answer explicitly abstains rather than hallucinating.

---

### Error responses

| Condition | Status |
|---|---|
| Missing `X-Tenant-Id` | `400` |
| Malformed UUID in `X-Tenant-Id` | `400` |
| Valid UUID not registered as a tenant | `401` |
| Database unreachable | `503` |

---

## Pluggable embedder

The `Embedder` protocol in `app/rag.py` requires one method: `embed(texts: list[str]) -> list[list[float]]`. Two implementations ship:

**StubEmbedder** (default, `EMBEDDING_PROVIDER=stub`)
Derives a deterministic 1536-dim unit vector from the SHA-256 hash of the text. Runs offline with no API key. Used for all tests. Vectors are not semantically meaningful — purely for exercising the index and isolation logic.

**OpenAIEmbedder** (`EMBEDDING_PROVIDER=openai`)
Calls `text-embedding-3-small` (1536 dims). Set `OPENAI_API_KEY` to activate. No code change required — only an env var swap.

To add a third provider (Cohere, Mistral, local sentence-transformers), implement the same two-method interface and add a branch to `get_embedder()`.

---

## Vector index

```sql
CREATE INDEX idx_chunks_embedding_hnsw
  ON chunks
  USING hnsw (embedding vector_cosine_ops)
  WITH (m = 16, ef_construction = 64);
```

HNSW (Hierarchical Navigable Small World) is a graph-based approximate nearest-neighbour index. It delivers sub-millisecond similarity search at millions of vectors. The `vector_cosine_ops` operator class matches the `<=>` cosine distance operator used at query time. Tune recall vs. speed with `SET hnsw.ef_search = N` per session.

---

## Local setup

### Prerequisites

- Docker Desktop
- Python 3.11+

### 1. Start PostgreSQL

```bash
docker compose up -d
```

The `pgvector/pgvector:pg16` image runs `db/init/01_schema_rls.sql` automatically on first boot, creating:
- Extensions: `uuid-ossp`, `vector`
- Tables: `tenants`, `documents`, `chunks`
- Role: `rag_app` (non-superuser, limited to DML)
- RLS policies on `documents` and `chunks`
- HNSW cosine index on `chunks.embedding`
- Two seed tenants for local dev and tests

### 2. Install dependencies

```bash
pip install -e ".[dev]"
```

For OpenAI embeddings:

```bash
pip install -e ".[dev,openai]"
```

### 3. Configure environment

```bash
copy .env.example .env
# edit .env if needed — defaults work with docker-compose
```

### 4. Start the API

```bash
# Windows
set DATABASE_URL=postgresql://rag_app:rag_app_pass@localhost:5432/ragdb
uvicorn app.main:app --reload

# Mac/Linux
DATABASE_URL=postgresql://rag_app:rag_app_pass@localhost:5432/ragdb uvicorn app.main:app --reload
```

API is at `http://localhost:8000`. Swagger UI at `http://localhost:8000/docs`.

### 5. Run the tests

```bash
# Windows
set DATABASE_URL=postgresql://rag_app:rag_app_pass@localhost:5432/ragdb
pytest -q tests/

# Mac/Linux
DATABASE_URL=postgresql://rag_app:rag_app_pass@localhost:5432/ragdb pytest -q tests/
```

### 6. Open the test console UI

```bash
# already running from setup — if not:
python -m http.server 5500 --directory ui
```

Open `http://localhost:5500` in a browser.

---

## Test console UI

`ui/index.html` is a single-file browser interface for manual testing. It requires no build step, no npm, no framework.

**Sections:**

- **Config bar** — set API base URL and active Tenant ID
- **Tenant switcher** — one-click buttons for Tenant Alpha, Tenant Beta, random UUID, invalid UUID, empty header
- **Ingest tab** — full form for `/ingest` with configurable chunk size and overlap
- **Query tab** — form for `/query`, renders each retrieved chunk with its distance score
- **Isolation Test Runner** — 5-step automated flow: ingest as Alpha, query as Alpha (expect hits), query as Beta (expect 0), no header (expect 400), bad UUID (expect 400). Shows PASSED / FAILED
- **Request log** — every request with timestamp, method, path, HTTP status, response preview

---

## Test coverage

`tests/test_tenant_isolation.py` covers:

| Test | Type | What it verifies |
|---|---|---|
| `test_health_ok` | Integration | `/health` returns 200 with live DB |
| `test_missing_tenant_header` | Integration | No header → 400, no DB touch |
| `test_missing_tenant_header_query` | Integration | No header on `/query` → 400 |
| `test_invalid_uuid_header` | Integration | Malformed UUID → 400 |
| `test_empty_tenant_header` | Integration | Empty string → 400 |
| `test_unknown_tenant_returns_401` | Integration | Valid UUID, not in DB → 401 |
| `test_ingest_and_retrieve_own_chunks` | Integration | Tenant A retrieves its own data |
| `test_cross_tenant_zero_leakage` | Integration | **Tenant B gets 0 results for Tenant A content** |
| `test_tenant_b_retrieves_own_content` | Integration | Tenant B retrieves its own data |
| `test_no_cross_contamination_after_both_ingest` | Integration | Neither tenant sees the other's data |
| `test_stub_embedder_deterministic` | Unit | Same text → same vector |
| `test_stub_embedder_different_texts` | Unit | Different texts → different vectors |
| `test_stub_embedder_dimension` | Unit | Output is exactly 1536 dims |
| `test_chunk_text_basic` | Unit | Long text splits into multiple chunks |
| `test_chunk_text_overlap` | Unit | Consecutive chunks share overlap chars |
| `test_chunk_text_empty` | Unit | Empty input → empty list |
| `test_synthesise_abstains_on_empty` | Unit | No chunks → abstain message |
| `test_synthesise_cites_chunks` | Unit | Answer contains chunk ID |

---

## Design decisions worth noting

**No separate vector database.** pgvector runs inside PostgreSQL, so the vector index and the RLS policy are in the same transaction scope. A separate vector DB (Pinecone, Weaviate, Qdrant) cannot participate in a PostgreSQL transaction, which would break the atomicity of the tenant context.

**Denormalised `tenant_id` in `chunks`.** The RLS policy on `chunks` reads `tenant_id` directly from the row. If `tenant_id` were only in `documents`, the policy would need a join, which the planner cannot apply before the index scan — turning every query into a full seq-scan.

**No WHERE clause in retrieval Python code.** `app/rag.py` deliberately omits a `WHERE tenant_id = ?` clause in the retrieval query. The DB enforces it. This is intentional: if someone removes the clause it still works. If RLS were removed from the DB without the WHERE clause, the query would be unscoped — but that is a separate DB migration that would be caught by the negative integration test.

**Fail-closed middleware.** `TenantMiddleware` returns before calling `call_next` on any validation failure. The connection pool is never acquired. This means a bad request cannot consume a DB connection even under heavy load.

---

## Seed tenants

Two tenants are pre-seeded by `01_schema_rls.sql` for local dev and tests:

| Name | UUID |
|---|---|
| tenant_alpha | `00000000-0000-0000-0000-000000000001` |
| tenant_beta  | `00000000-0000-0000-0000-000000000002` |

---

## Further reading

- `ARCHITECTURE.md` — why app-level WHERE is insufficient, pooling modes, EXPLAIN ANALYZE walkthrough
- `LEARNING.md` — concept-by-concept breakdown, annotated code, common pitfalls, extension exercises
- `docs/specs/requirements.md` — full acceptance criteria
- `docs/specs/design.md` — architecture diagram, data flow, component contracts
