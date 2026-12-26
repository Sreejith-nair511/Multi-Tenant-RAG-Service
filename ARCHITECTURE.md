# Architecture — Multi-Tenant RAG Service

## Overview

This service lets multiple tenants share a single PostgreSQL database and a single vector index while guaranteeing that each tenant's data is completely invisible to all other tenants. The isolation is enforced at the database engine level, not in application code.

---

## Why App-Level `WHERE tenant_id = ?` Is Insufficient

Application-level filtering is a **single point of failure**. Any of the following breaks it without triggering a test failure:

| Failure mode | Consequence |
|---|---|
| A developer adds a new query and forgets the WHERE clause | Full cross-tenant data exposure |
| An ORM generates a subquery or CTE that strips the predicate | Silent data leak |
| SQL injection modifies or removes the predicate | Attacker reads any tenant's data |
| A bug in middleware means `tenant_id` is set to the wrong value | Wrong tenant sees another's data |
| A code path added for analytics, migrations, or admin omits the filter | Accidental broad access |

PostgreSQL Row-Level Security (RLS) is enforced **inside the query executor** for every statement touching a protected table, regardless of how the SQL was constructed. The database applies the policy *after* parsing and planning but *before* returning rows. There is no SQL you can write as the `rag_app` role that bypasses it.

The combination of:
- `FORCE ROW LEVEL SECURITY` (removes the table-owner bypass),
- `rag_app` as a non-superuser role (removes superuser bypass), and
- `NULLIF(current_setting(…), '')::uuid` guard (blocks queries with no tenant context set)

means the worst case is zero rows returned, never cross-tenant exposure.

---

## Transaction-Local Tenant Context

```sql
SELECT set_config('app.tenant_id', '550e8400-…', true);
--                                                ^^^^
--                                                true = transaction-local
```

The third argument `true` makes this a transaction-local GUC (equivalent to `SET LOCAL`). PostgreSQL resets it automatically when the transaction ends — `COMMIT` or `ROLLBACK`. This is crucial for connection pooling:

```
Request 1 (Tenant A)  →  acquire conn  →  BEGIN  →  set_config(…A…,true)  →  SELECT  →  COMMIT
                                                                                            ↓ GUC reset
Request 2 (Tenant B)  →  reuse conn    →  BEGIN  →  set_config(…B…,true)  →  SELECT  →  COMMIT
```

If Request 1 had used a session-level GUC (`set_config(…, false)`), Request 2 would see Tenant A's ID until it was explicitly overwritten. Transaction-local resets eliminate this race.

---

## Pooling Compatibility

| Pool mode | Safe? | Notes |
|---|---|---|
| asyncpg internal pool | ✅ | Used here. Transaction boundary is explicit in `get_conn`. |
| PgBouncer transaction mode | ✅ | Each transaction goes to a backend; GUC resets at COMMIT. |
| PgBouncer session mode | ✅ | Wasteful but safe. |
| PgBouncer statement mode | ❌ | Splits transactions across backends. Never use with SET LOCAL. |

---

## EXPLAIN ANALYZE Verification

After running `docker compose up -d` and loading data, verify that the HNSW index is used:

```sql
-- Connect as rag_app:
-- psql postgresql://rag_app:rag_app_pass@localhost:5432/ragdb

-- Set tenant context manually for the EXPLAIN session:
BEGIN;
SELECT set_config('app.tenant_id', '00000000-0000-0000-0000-000000000001', true);

EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT)
SELECT id, content, embedding <=> '[0.1,0.2,…]'::vector AS dist
FROM chunks
ORDER BY embedding <=> '[0.1,0.2,…]'::vector
LIMIT 5;

ROLLBACK;
```

**What to look for in the plan:**

```
Limit  (cost=… rows=5 …)
  ->  Index Scan using idx_chunks_embedding_hnsw on chunks
        Filter: (tenant_id = '00000000…'::uuid)   ← RLS filter applied
        Index Cond: (embedding <=> '…'::vector)    ← HNSW used
```

If you see `Seq Scan` instead of `Index Scan using idx_chunks_embedding_hnsw`, the table may be too small to trigger the index (PostgreSQL's planner chooses seq scan for tiny tables). Load at least a few hundred chunks to force index usage, or hint with `SET enable_seqscan = off`.

---

## Reproducible Local Run

### 1. Start PostgreSQL

```bash
docker compose up -d
# Wait for health check to pass (10–30 seconds):
docker compose ps
# STATUS should show: healthy
```

The `docker-entrypoint-initdb.d` volume mount runs `01_schema_rls.sql` automatically on first boot, creating the schema, roles, indexes, RLS policies, and seed tenants.

### 2. Install Python dependencies

```bash
pip install -e ".[dev]"
# or
pip install fastapi uvicorn asyncpg pydantic pytest pytest-asyncio httpx
```

### 3. Start the API server

```bash
# Uses stub embedder by default (no API key needed)
DATABASE_URL=postgresql://rag_app:rag_app_pass@localhost:5432/ragdb \
  uvicorn app.main:app --reload --port 8000
```

### 4. Run the tests

```bash
DATABASE_URL=postgresql://rag_app:rag_app_pass@localhost:5432/ragdb \
  pytest -q tests/
```

### 5. Manual smoke test with curl

```bash
# Health
curl http://localhost:8000/health

# Ingest as Tenant A
curl -X POST http://localhost:8000/ingest \
  -H "Content-Type: application/json" \
  -H "X-Tenant-Id: 00000000-0000-0000-0000-000000000001" \
  -d '{"title": "RLS Guide", "content": "Row-Level Security enforces isolation at the DB layer."}'

# Query as Tenant A (should return chunk)
curl -X POST http://localhost:8000/query \
  -H "Content-Type: application/json" \
  -H "X-Tenant-Id: 00000000-0000-0000-0000-000000000001" \
  -d '{"query": "database isolation"}'

# Query as Tenant B (should return zero chunks)
curl -X POST http://localhost:8000/query \
  -H "Content-Type: application/json" \
  -H "X-Tenant-Id: 00000000-0000-0000-0000-000000000002" \
  -d '{"query": "database isolation"}'
```

---

## Index Design Rationale

### B-tree on `tenant_id`
The RLS policy filter `tenant_id = <uuid>` benefits from a standard B-tree index. Without it, every RLS policy evaluation would scan the full table.

### HNSW on `embedding`
Hierarchical Navigable Small World (HNSW) is an approximate nearest-neighbour (ANN) graph index. Key properties:

- **Build time**: `m=16, ef_construction=64` are conservative defaults. Higher values improve recall at the cost of build time and memory.
- **Query time**: controlled by `hnsw.ef_search` (session-level). Default is 40. Higher = better recall, slower query.
- **Cosine distance**: `vector_cosine_ops` with `<=>` operator. Vectors should be L2-normalised for cosine to equal inner product (the stub embedder normalises by default).

---

## Security Threat Model

| Threat | Mitigation |
|---|---|
| Developer forgets WHERE clause | RLS on DB enforces it regardless |
| SQL injection removes predicate | RLS cannot be removed by injected SQL |
| Stolen `rag_app` credentials | Still scoped to one tenant per request |
| App sets wrong tenant_id | Only that tenant's data visible; no escalation |
| App sets no tenant_id | NULLIF guard → policy = false → zero rows |
| Superuser connection in data path | `rag_app` is non-superuser; migration scripts use owner role separately |
