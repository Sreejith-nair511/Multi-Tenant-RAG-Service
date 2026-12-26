# Design — Multi-Tenant RAG Service

## 1. System Diagram

```
Client
  │
  │  X-Tenant-Id: <uuid>
  ▼
┌──────────────────────────────────────┐
│  FastAPI  (app/main.py)              │
│  ┌────────────────────────────────┐  │
│  │ TenantMiddleware               │  │
│  │  • validate UUID               │  │
│  │  • 400/401 on failure          │  │
│  └────────────┬───────────────────┘  │
│               │ tenant_id (UUID)      │
│  ┌────────────▼───────────────────┐  │
│  │ /ingest  /query  /health       │  │
│  └────────────┬───────────────────┘  │
└───────────────┼──────────────────────┘
                │
                │ async with get_conn(tenant_id) as conn:
                ▼
┌──────────────────────────────────────┐
│  app/db.py                           │
│  • asyncpg connection pool           │
│  • BEGIN                             │
│  • set_config('app.tenant_id',…,true)│
│  • yield conn                        │
│  • COMMIT / ROLLBACK                 │
└───────────────┬──────────────────────┘
                │
                ▼
┌──────────────────────────────────────┐
│  PostgreSQL  (rag_app role)          │
│  ┌──────────────────────────────┐   │
│  │ RLS Policy on chunks         │   │
│  │  tenant_id = current_setting │   │
│  │  ('app.tenant_id',true)::uuid│   │
│  └──────────────────────────────┘   │
│  HNSW index: embedding <=> query    │
└──────────────────────────────────────┘
```

---

## 2. Component Responsibilities

### `app/db.py`
- Manages an `asyncpg` connection pool (min 2, max 10).
- Exposes `get_conn(tenant_id: UUID)` — an async context manager that:
  1. Acquires a connection.
  2. Opens a transaction.
  3. Calls `set_config('app.tenant_id', str(tenant_id), true)`.
  4. Yields the connection.
  5. Commits on clean exit, rolls back on exception.
- Raises `ValueError` immediately if `tenant_id` is not a valid UUID (belt-and-suspenders; middleware catches this first).

### `app/rag.py`
- **Chunker**: splits text by sentence boundary, then fills chunks up to `chunk_size` characters with `chunk_overlap` overlap.
- **Embedder** (protocol / interface):
  - `StubEmbedder`: returns a deterministic unit vector derived from `hashlib.sha256(text)` padded to 1536 dims. Used in tests and when `EMBEDDING_PROVIDER=stub`.
  - `OpenAIEmbedder`: calls `openai.Embedding.create` model `text-embedding-3-small` when `EMBEDDING_PROVIDER=openai`.
- **Retriever**: runs `SELECT … ORDER BY embedding <=> $1 LIMIT $2` inside the tenant-scoped transaction.
- **Synthesiser**: formats a grounded answer. If `chunks` is empty → abstain message. Otherwise references chunk IDs inline.

### `app/main.py`
- `TenantMiddleware` (Starlette `BaseHTTPMiddleware`):
  - Extracts `X-Tenant-Id`.
  - Validates UUID format; sets `request.state.tenant_id`.
  - Skips validation for `/health`.
- Route handlers are thin: validate Pydantic models, delegate to `rag.py` functions, return responses.

---

## 3. Database Schema (summary)

```
tenants(id PK, name, created_at)
    │
    └─< documents(id PK, tenant_id FK→tenants, title, source_uri, created_at)
            │
            └─< chunks(id PK, document_id FK→documents, tenant_id, content,
                        embedding vector(1536), chunk_index, created_at)
```

- `tenant_id` is **denormalised** into `chunks` to allow the RLS policy to filter without a join (join would bypass the policy on `documents`).
- HNSW index on `embedding` with `vector_cosine_ops`.
- B-tree index on `chunks(tenant_id)` for the RLS filter fast-path.

---

## 4. Security Design — Why App-Level `WHERE tenant_id = ?` Is Insufficient

App-level filtering is a **single layer** that can be bypassed by:
- A bug that forgets the WHERE clause.
- An ORM that generates unexpected queries.
- A direct SQL injection that modifies or removes the predicate.
- Future developers adding a new query path without realising it needs the filter.

PostgreSQL RLS is enforced **inside the database engine** for every statement, regardless of how the query was constructed. Combined with `FORCE ROW LEVEL SECURITY`, not even the table owner can bypass it in the data path.

The `set_config` transaction-local approach ensures:
- Pool connections reset context automatically (no sticky state).
- If the application forgets to set the config, the NULLIF guard returns NULL and the policy evaluates to false → zero rows returned or error raised, never cross-tenant data.

---

## 5. Embedding Dimension Rationale

`text-embedding-3-small` outputs 1536 dimensions. The HNSW index is created with `vector_cosine_ops` matching the `<=>` cosine distance operator used at query time. The stub embedder also produces 1536-dim vectors (hash-derived, L2-normalised) so tests run against the real index.

---

## 6. Data Flow — Ingest

```
POST /ingest
  body: { title, content, source_uri? }
  header: X-Tenant-Id: <uuid>
    │
    ├─ TenantMiddleware validates UUID
    ├─ Pydantic validates body
    ├─ rag.chunk_text(content) → [chunk_texts]
    ├─ rag.embed_texts([chunk_texts]) → [vectors]
    ├─ db.get_conn(tenant_id):
    │    INSERT INTO documents …
    │    INSERT INTO chunks (batch) …
    └─ return { document_id, chunk_count }
```

## 7. Data Flow — Query

```
POST /query
  body: { query, top_k? }
  header: X-Tenant-Id: <uuid>
    │
    ├─ TenantMiddleware validates UUID
    ├─ rag.embed_texts([query]) → [query_vector]
    ├─ db.get_conn(tenant_id):
    │    SELECT id, content, embedding <=> $vector AS distance
    │    FROM chunks
    │    ORDER BY distance LIMIT top_k
    │    -- RLS silently enforces tenant_id filter
    ├─ rag.synthesise(query, chunks) → answer
    └─ return { chunks: [...], answer }
```
