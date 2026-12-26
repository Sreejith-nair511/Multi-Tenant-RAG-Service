-- =============================================================================
-- 01_schema_rls.sql
-- Multi-Tenant RAG Service — Schema with Row-Level Security
--
-- Execution order guaranteed by filename prefix; runs once on docker init.
-- =============================================================================

-- ---------------------------------------------------------------------------
-- 0. Extensions
-- ---------------------------------------------------------------------------
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS vector;          -- pgvector

-- ---------------------------------------------------------------------------
-- 1. Application role  (non-superuser, no CREATEDB, no CREATEROLE)
-- ---------------------------------------------------------------------------
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag_app') THEN
    CREATE ROLE rag_app LOGIN PASSWORD 'rag_app_pass';
  END IF;
END;
$$;

-- ---------------------------------------------------------------------------
-- 2. Tables
-- ---------------------------------------------------------------------------

-- tenants — lookup table; not RLS-protected because every role may read it
CREATE TABLE IF NOT EXISTS tenants (
  id          uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
  name        text NOT NULL UNIQUE,
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- documents — one row per ingested source document
CREATE TABLE IF NOT EXISTS documents (
  id          uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
  tenant_id   uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  title       text NOT NULL,
  source_uri  text,
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- chunks — the indexed unit: text + 1536-dim vector embedding
CREATE TABLE IF NOT EXISTS chunks (
  id          uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
  document_id uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  tenant_id   uuid NOT NULL,                 -- denormalised for fast RLS filter
  content     text NOT NULL,
  embedding   vector(1536) NOT NULL,
  chunk_index integer NOT NULL DEFAULT 0,    -- position within document
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- 3. Indexes
-- ---------------------------------------------------------------------------

-- Fast equality lookup for the RLS filter
CREATE INDEX IF NOT EXISTS idx_documents_tenant
  ON documents (tenant_id);

CREATE INDEX IF NOT EXISTS idx_chunks_tenant
  ON chunks (tenant_id);

-- HNSW cosine-distance index for approximate nearest-neighbour search.
-- m=16, ef_construction=64 are good defaults; tune ef_search at query time.
CREATE INDEX IF NOT EXISTS idx_chunks_embedding_hnsw
  ON chunks
  USING hnsw (embedding vector_cosine_ops)
  WITH (m = 16, ef_construction = 64);

-- ---------------------------------------------------------------------------
-- 4. Row-Level Security
-- ---------------------------------------------------------------------------

ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents FORCE ROW LEVEL SECURITY;   -- owner cannot bypass

ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks FORCE ROW LEVEL SECURITY;

-- Policy logic:
--   current_setting('app.tenant_id', true) returns '' if unset (the 'true'
--   flag suppresses the error).  NULLIF converts '' → NULL, so the cast
--   fails and the entire expression evaluates to NULL (= false), blocking
--   the query.  This is the fail-closed guarantee.

CREATE POLICY tenant_isolation_documents
  ON documents
  USING (
    tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
  );

CREATE POLICY tenant_isolation_chunks
  ON chunks
  USING (
    tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
  );

-- ---------------------------------------------------------------------------
-- 5. Grants  (rag_app can do DML but cannot ALTER or DROP)
-- ---------------------------------------------------------------------------
GRANT USAGE ON SCHEMA public TO rag_app;

GRANT SELECT, INSERT, UPDATE, DELETE ON tenants    TO rag_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON documents  TO rag_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON chunks     TO rag_app;

-- sequences created by uuid_generate_v4 live in pg_catalog; UUIDs do not
-- require a sequence grant.  If you switch to BIGSERIAL uncomment below:
-- GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO rag_app;

-- ---------------------------------------------------------------------------
-- 6. Seed tenants for local dev / tests (idempotent)
-- ---------------------------------------------------------------------------
INSERT INTO tenants (id, name) VALUES
  ('00000000-0000-0000-0000-000000000001', 'tenant_alpha'),
  ('00000000-0000-0000-0000-000000000002', 'tenant_beta')
ON CONFLICT (id) DO NOTHING;
