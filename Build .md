---
inclusion: always
---
# Multi-Tenant RAG Security Rules

- Enforce tenant isolation at the database layer using PostgreSQL Row-Level Security (RLS) on both `documents` and `chunks`.
- Never connect application request handlers as the table owner or superuser; use a restricted `rag_app` role with `FORCE ROW LEVEL SECURITY` where applicable.
- Set `app.tenant_id` transaction-locally (`set_config('app.tenant_id', $1, true)` / `SET LOCAL`) inside the same transaction as every query so pooled connections never leak state across requests.
- Every vector similarity query (`<=>` / `<->`) must run inside the tenant-scoped transaction and return `tenant_id` metadata only for authorized rows.
- Every schema or query change must include or update a negative integration test proving Tenant A cannot read or retrieve Tenant B's chunks.