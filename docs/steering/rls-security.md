---
inclusion: always
---

# RLS Security Rules — Multi-Tenant RAG Service

## Database Role Policy
- **Never** connect request handlers as the table owner or a superuser.
- All application queries run as the `rag_app` role.
- Tables `documents` and `chunks` carry `ALTER TABLE … FORCE ROW LEVEL SECURITY` so the owner bypass is removed even during migrations.

## Tenant Context Setup
- Inside every request transaction, call `set_config('app.tenant_id', $tenant_id, true)` **before** any DML or SELECT.
- The third argument (`true`) makes the setting transaction-local: it resets automatically on `COMMIT` or `ROLLBACK`, so a pooled connection never leaks a tenant ID across requests.
- The DB-side policy reads `NULLIF(current_setting('app.tenant_id', true), '')::uuid`. The `NULLIF` guard turns an empty string into `NULL`, causing the policy to evaluate to `false` and block the query entirely.

## Fail-Closed Rule
- If `X-Tenant-Id` is absent, empty, or not a valid UUID, the FastAPI middleware returns `400` or `401` **before** acquiring a database connection.
- `app/db.py` raises `ValueError` when `set_tenant_context` receives an invalid UUID to prevent silent failures.

## Mandatory Negative Tests
- Every PR that changes a schema file (`db/`) or a query file (`app/`) **must** include or update a test in `tests/test_tenant_isolation.py` that:
  1. Ingests at least one chunk as Tenant A.
  2. Queries as Tenant B with identical search text.
  3. Asserts that **zero** chunks from Tenant A are returned.
- CI blocks merges if this test file is deleted or if the negative-isolation test is removed.

## EXPLAIN ANALYZE Verification
- After any index change run:
  ```sql
  EXPLAIN ANALYZE
  SELECT id FROM chunks
  WHERE tenant_id = '<uuid>'
  ORDER BY embedding <=> '[…]'
  LIMIT 5;
  ```
  Confirm the plan uses the HNSW index and the `tenant_id` filter appears as a bitmap scan or index condition, not a full-table seq-scan.

## Pooling Caveat
- PgBouncer in **transaction mode** is compatible because the tenant config is transaction-local.
- PgBouncer in session mode is also safe but wastes connections.
- Never use statement-level pooling with this design; statement pooling splits transactions across backend connections.
