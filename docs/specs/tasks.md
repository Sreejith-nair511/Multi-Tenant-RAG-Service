# Tasks — Multi-Tenant RAG Service

## Phase 1 — Infrastructure & Schema

- [x] **T-01** Create `.kiro/steering/rls-security.md` with RLS enforcement rules
- [x] **T-02** Create `.kiro/hooks/test-on-save.json` triggering `pytest -q` on Python/SQL file saves
- [x] **T-03** Create `docker-compose.yml` with `pgvector/pgvector:pg16` image and volume mounts
- [x] **T-04** Create `db/init/01_schema_rls.sql`:
  - Extensions: `uuid-ossp`, `vector`
  - Tables: `tenants`, `documents`, `chunks`
  - Indexes: `tenant_id` B-tree, HNSW cosine on `embedding`
  - `rag_app` role with minimal grants
  - RLS policies using `NULLIF(current_setting(…))::uuid`
  - `FORCE ROW LEVEL SECURITY` on both tenant tables
  - Seed two dev tenants

## Phase 2 — Spec Documents

- [x] **T-05** Write `requirements.md` covering FR, SR, NFR, and acceptance criteria
- [x] **T-06** Write `design.md` covering architecture diagram, component responsibilities, security rationale
- [x] **T-07** Write `tasks.md` (this file)

## Phase 3 — Application Code

- [x] **T-08** Implement `app/db.py`:
  - `asyncpg` pool initialisation and teardown
  - `get_conn(tenant_id)` async context manager
  - Transaction-scoped `set_config` call
  - Fail-closed UUID validation

- [x] **T-09** Implement `app/rag.py`:
  - `Embedder` protocol (abstract interface)
  - `StubEmbedder` — deterministic, offline, 1536-dim
  - `OpenAIEmbedder` — real provider (env-gated)
  - `chunk_text(text, chunk_size, chunk_overlap)` function
  - `retrieve(conn, query_vector, top_k)` function
  - `synthesise(query, chunks)` grounded answer builder

- [x] **T-10** Implement `app/main.py`:
  - `TenantMiddleware` (validate UUID, 400/401 on failure, skip `/health`)
  - `GET /health` — DB connectivity check
  - `POST /ingest` — chunking + embedding + bulk insert
  - `POST /query` — embed + retrieve + synthesise

## Phase 4 — Tests

- [x] **T-11** Implement `tests/test_tenant_isolation.py`:
  - `test_health_ok` — health endpoint returns 200
  - `test_missing_tenant_header` — returns 400
  - `test_invalid_uuid_header` — returns 400
  - `test_ingest_and_retrieve_own_chunks` — Tenant A retrieves its own data
  - `test_cross_tenant_zero_leakage` — Tenant B gets zero results for Tenant A content
  - `test_missing_tenant_in_db` — valid UUID not in tenants table returns 401

## Phase 5 — Documentation

- [x] **T-12** Write `ARCHITECTURE.md`:
  - Why app-level WHERE is insufficient
  - Transaction-local config and pooling caveats
  - EXPLAIN ANALYZE verification steps
  - Local run commands

- [x] **T-13** Write `LEARNING.md`:
  - Core concepts explained for learners
  - Annotated code walkthrough
  - Common pitfalls and how this design avoids them
  - Exercises and extension ideas

## Phase 6 — Python Project Config

- [x] **T-14** Create `pyproject.toml` with dependencies and pytest config
- [x] **T-15** Create `.env.example` with all required environment variables

---

## Dependency Order

```
T-01..T-04  (infra)
     ↓
T-05..T-07  (spec)
     ↓
T-08 (db.py) → T-09 (rag.py) → T-10 (main.py)
     ↓
T-11 (tests)
     ↓
T-12..T-15  (docs + config)
```
