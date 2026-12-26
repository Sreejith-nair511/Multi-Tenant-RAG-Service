# Learning Guide — Multi-Tenant RAG Service

This guide is for developers who want to understand *why* each design decision was made, not just what the code does. Read it alongside the source files.

---

## Part 1 — The Core Problem: Sharing a Database Safely

### What is multi-tenancy?

Multi-tenancy means multiple independent customers ("tenants") share one application instance and one database. The goal is cost efficiency: one server, many customers. The risk is isolation failure: Customer A accidentally (or deliberately) reading Customer B's data.

### Three isolation strategies (and their trade-offs)

| Strategy | How | Risk |
|---|---|---|
| Separate databases | Each tenant has its own DB | Highest isolation, highest ops cost (N databases, N migrations) |
| Separate schemas | One DB, one schema per tenant | Good isolation, still complex migrations |
| Shared tables + RLS | One table, `tenant_id` column, DB enforces filtering | Lowest cost, requires careful security design |

This project uses the **shared tables + RLS** strategy. It is the hardest to get right but the most scalable.

---

## Part 2 — PostgreSQL Row-Level Security Deep Dive

### What RLS actually does

RLS adds a **predicate** to every query automatically. When you write:

```sql
SELECT * FROM chunks;
```

PostgreSQL rewrites it internally (after applying the policy) to something like:

```sql
SELECT * FROM chunks
WHERE tenant_id = current_setting('app.tenant_id', true)::uuid;
```

This rewrite happens inside the query executor, after parsing, so there is no SQL you can write (as `rag_app`) that avoids it.

### Enabling RLS step by step

```sql
-- Step 1: Enable RLS on the table
ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;

-- Step 2: FORCE it (removes the table owner bypass)
ALTER TABLE chunks FORCE ROW LEVEL SECURITY;

-- Step 3: Create the policy
CREATE POLICY tenant_isolation_chunks
  ON chunks
  USING (
    tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
  );
```

**Why `USING` and not `WITH CHECK`?**
- `USING` applies to SELECT, UPDATE, DELETE (reading rows).
- `WITH CHECK` applies to INSERT, UPDATE (writing rows).
- If you omit `WITH CHECK`, PostgreSQL uses the `USING` expression for writes too — which is what we want.

### The `NULLIF` guard explained

```sql
NULLIF(current_setting('app.tenant_id', true), '')::uuid
-- Step by step:
-- 1. current_setting('app.tenant_id', true)
--    Returns the GUC value, or '' if not set (the `true` suppresses the error)
-- 2. NULLIF(value, '')
--    Returns NULL if value is '', otherwise returns value
-- 3. ::uuid cast
--    Converts the string to UUID, or fails if invalid
-- 4. tenant_id = NULL
--    Always evaluates to NULL (not true), so the row is BLOCKED
```

If your application code forgets to call `set_config`, the GUC returns `''`, NULLIF returns `NULL`, and the policy blocks all rows. This is "fail-closed": the safe state is no data, not all data.

### FORCE ROW LEVEL SECURITY

By default, the **table owner** bypasses RLS. This is a PostgreSQL design decision for administrative convenience. `FORCE ROW LEVEL SECURITY` removes that bypass:

```sql
ALTER TABLE chunks FORCE ROW LEVEL SECURITY;
```

Combined with connecting as `rag_app` (not `postgres`), this means no role in the data path can skip the policy.

---

## Part 3 — Transaction-Local GUCs and Connection Pooling

### What is a GUC?

GUC = Grand Unified Configuration. PostgreSQL's internal name for configuration parameters. `app.tenant_id` is a custom GUC in the `app.*` namespace.

### Session-local vs transaction-local

```sql
-- Session-local: persists until changed or connection closed
SET app.tenant_id = '...';
-- or
SELECT set_config('app.tenant_id', '...', false);  -- false = session scope

-- Transaction-local: resets automatically on COMMIT or ROLLBACK
SET LOCAL app.tenant_id = '...';
-- or
SELECT set_config('app.tenant_id', '...', true);   -- true = transaction scope
```

**Always use transaction-local (`true`) in connection pools.** Here's why:

```
Timeline with session-local (WRONG):
  conn acquired by Request 1 (Tenant A)
  → set_config('app.tenant_id', 'A', false)
  → query runs correctly for A
  → COMMIT
  → connection returned to pool
  conn reused by Request 2 (Tenant B)
  → app.tenant_id is STILL 'A' (session scope!)
  → if set_config is omitted or fails, B sees A's data
  → SECURITY BREACH

Timeline with transaction-local (CORRECT):
  conn acquired by Request 1 (Tenant A)
  → BEGIN
  → set_config('app.tenant_id', 'A', true)
  → query runs correctly for A
  → COMMIT  ← GUC automatically resets to default ('')
  → connection returned to pool
  conn reused by Request 2 (Tenant B)
  → BEGIN
  → set_config('app.tenant_id', 'B', true)  ← fresh start, guaranteed
  → query runs correctly for B
  → COMMIT
```

### How asyncpg handles transactions

In `app/db.py`, the `get_conn` context manager uses asyncpg's `conn.transaction()` context manager:

```python
async with pool.acquire() as conn:
    async with conn.transaction():           # BEGIN
        await conn.execute(
            "SELECT set_config('app.tenant_id', $1, true)", tid_str
        )
        yield conn                           # caller uses conn here
                                             # COMMIT on clean exit
                                             # ROLLBACK on exception
```

The `transaction()` context manager guarantees the transaction boundaries, so the GUC always resets.

---

## Part 4 — Vector Search with pgvector

### What is an embedding?

An embedding is a list of numbers (a vector) that represents the *meaning* of text. Texts with similar meaning have vectors that point in similar directions. The distance between vectors measures semantic similarity.

```
"Row-Level Security enforces isolation" → [0.12, -0.34, 0.09, … ] (1536 numbers)
"RLS prevents cross-tenant data access" → [0.11, -0.33, 0.10, … ] (similar direction)
"The sky is blue today"                 → [-0.45, 0.22, -0.67, …] (very different)
```

### Cosine distance

This project uses `<=>` (cosine distance, 0 to 2 range):
- `0.0` = identical direction (most similar)
- `1.0` = perpendicular (unrelated)
- `2.0` = opposite direction

For normalised vectors, cosine distance = 2 × (1 − cosine similarity).

### HNSW index

HNSW (Hierarchical Navigable Small World) is a graph-based approximate nearest-neighbour (ANN) index. It trades a tiny bit of recall accuracy for massive speed improvements over brute-force scan.

```sql
CREATE INDEX idx_chunks_embedding_hnsw
  ON chunks
  USING hnsw (embedding vector_cosine_ops)
  WITH (m = 16, ef_construction = 64);
```

- `m = 16`: each node connects to 16 neighbours in the graph. Higher = better recall, more memory.
- `ef_construction = 64`: exploration width during index build. Higher = better index quality, slower build.
- At query time: `SET hnsw.ef_search = 100` for higher recall (default 40).

### Why vectors are denormalised into the `chunks` table

A chunk needs its embedding co-located for the ORDER BY / LIMIT scan to use the index. Storing embeddings in a separate table would require a join before the index scan, which the planner cannot optimise as effectively.

---

## Part 5 — RAG (Retrieval-Augmented Generation)

### The three-step pattern

```
1. Retrieve  — find the K most relevant text chunks from the knowledge base
2. Augment   — combine the query with the retrieved chunks
3. Generate  — produce an answer grounded in the retrieved context
```

Without retrieval, an LLM answers from training data alone — which may be stale, wrong, or not contain your proprietary information. RAG grounds the answer in your actual documents.

### Grounding and citation

This service enforces grounded answers in code:

```python
def synthesise(query, chunks):
    if not chunks:
        return "I could not find any relevant information..."
    # answer can only reference chunk IDs that were returned
```

In a production system you would pass the chunks as context to an LLM with a system prompt like: *"Answer ONLY from the provided context. Cite the chunk ID for every claim."*

### The stub embedder trick

For tests and local dev, we use a deterministic hash-based embedder instead of calling OpenAI. This means:
- Tests run offline (no API key, no cost, no flakiness from rate limits).
- Results are reproducible (same input = same vector, every time).
- The HNSW index still gets exercised with real 1536-dim vectors.

The trade-off: stub vectors have no semantic meaning. A query for "database" won't retrieve a chunk about "database" — it retrieves whatever chunk has the most similar hash. This is fine for isolation tests (we only care that tenant B sees zero results, not that the results are semantically correct).

---

## Part 6 — FastAPI Middleware Pattern

### How TenantMiddleware works

```
Request arrives
     ↓
TenantMiddleware.dispatch()
     ├── is path in SKIP_TENANT_VALIDATION? → skip, continue
     ├── X-Tenant-Id header missing? → return 400 immediately
     ├── not a valid UUID? → return 400 immediately
     ├── UUID not in tenants table? → return 401 immediately
     └── all good → set request.state.tenant_id → continue to route handler
```

The middleware returns early (before calling `call_next`) when validation fails. This means the route handler never runs, the DB pool is never touched, and no tenant data is ever queried.

### Why `request.state`?

FastAPI's `request.state` is a simple bag for per-request data. It is not shared between requests. Setting `request.state.tenant_id` in middleware makes the validated UUID available to every downstream route handler without passing it as a parameter.

---

## Part 7 — Common Pitfalls and How This Design Avoids Them

### Pitfall 1: Forgetting to set the GUC

**Risk**: developer adds a new query that connects to the DB without going through `get_conn`.

**Mitigation**: The NULLIF guard in the RLS policy returns zero rows when the GUC is unset. The fail-closed test (`test_missing_tenant_header`) would catch any endpoint that bypasses middleware.

### Pitfall 2: Using session-scoped GUC

**Risk**: set_config called with `false` as the third argument; GUC persists across connection reuse.

**Mitigation**: Code review rule in `.kiro/steering/rls-security.md` explicitly requires the third argument to be `true`. The test `test_cross_tenant_zero_leakage` would catch leakage caused by session-scoped GUCs under concurrent load.

### Pitfall 3: Connecting as superuser

**Risk**: if `DATABASE_URL` uses the `postgres` superuser, RLS is bypassed entirely (superusers always bypass RLS unless FORCE is set, and even then only in specific configs).

**Mitigation**: `.env.example` defaults to `rag_app`. The steering rule explicitly forbids superuser connections. FORCE ROW LEVEL SECURITY adds an extra DB-level guard.

### Pitfall 4: Missing negative test

**Risk**: someone removes the cross-tenant isolation test because it is "slow" or "flaky".

**Mitigation**: `.kiro/steering/rls-security.md` mandates the negative test for every PR touching schema or query code. The hook `test-on-save.json` runs the full pytest suite on every file save.

### Pitfall 5: Embedding dimension mismatch

**Risk**: switching from one embedding model to another that produces different-length vectors breaks the index.

**Mitigation**: `EMBEDDING_DIM = 1536` is a single constant in `rag.py`. The schema uses `vector(1536)`. Changing the model requires changing both, which surfaces as a migration.

---

## Part 8 — Extension Ideas

Once you understand the basics, try these:

1. **Add a document update endpoint** (`PUT /documents/{doc_id}`) — what happens to old chunks? How do you handle re-chunking and re-embedding atomically?

2. **Add tenant quota enforcement** — store a `max_chunks` limit in the `tenants` table and enforce it in the ingest transaction before inserting.

3. **Swap in a real LLM for synthesis** — replace `synthesise()` with an OpenAI chat completion call. Keep the "cite only returned chunk IDs" rule in the system prompt.

4. **Benchmark the HNSW index** — use `pgbench` or a custom script to measure QPS at 10k, 100k, and 1M chunks. Experiment with `ef_search` values and plot recall vs. latency.

5. **Add PgBouncer** — put PgBouncer in transaction mode in front of PostgreSQL. Verify (with the existing tests) that isolation still holds.

6. **Implement chunk deduplication** — store a hash of `content` in the `chunks` table and skip re-embedding if the same content is ingested again.

7. **Add an admin endpoint** (separate service, not `rag_app` role) — expose `GET /admin/tenants/{id}/stats` returning chunk count, document count, and last ingested timestamp. Connect as a read-only admin role that bypasses RLS.

8. **Write a property-based test** — use `hypothesis` to generate random tenant pairs and verify that for any two distinct tenants, ingested data never crosses.

---

## Quick Reference

| File | What it does |
|---|---|
| `db/init/01_schema_rls.sql` | Schema, RLS policies, roles, indexes, seed data |
| `app/db.py` | Pool management, `get_conn` transaction context manager |
| `app/rag.py` | Embedder interface + stub, chunker, retriever, synthesiser |
| `app/main.py` | FastAPI app, TenantMiddleware, /health /ingest /query |
| `tests/test_tenant_isolation.py` | Integration + unit tests, including cross-tenant zero-leakage |
| `.kiro/steering/rls-security.md` | Team rules enforced in Kiro on every file edit |
| `.kiro/hooks/test-on-save.json` | Auto-runs pytest on Python/SQL saves |
| `ARCHITECTURE.md` | Deep-dive: why RLS > app-level filtering, pooling caveats, EXPLAIN |

---

## Glossary

| Term | Meaning |
|---|---|
| RLS | Row-Level Security — PostgreSQL feature that filters rows per-policy |
| GUC | Grand Unified Configuration — PostgreSQL's config parameter system |
| HNSW | Hierarchical Navigable Small World — graph-based ANN index in pgvector |
| ANN | Approximate Nearest Neighbour — fast but not guaranteed exact |
| RAG | Retrieval-Augmented Generation — ground LLM answers in retrieved docs |
| Embedding | Fixed-length float vector representing text meaning |
| Cosine distance | Angle-based distance between vectors (0=same direction, 2=opposite) |
| Fail-closed | Default safe state is "deny all", not "allow all" |
| Transaction-local | GUC resets automatically at COMMIT/ROLLBACK |
| Denormalisation | Copying `tenant_id` into `chunks` to avoid a join in the hot path |
