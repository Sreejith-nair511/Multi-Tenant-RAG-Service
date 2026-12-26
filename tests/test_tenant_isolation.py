"""
tests/test_tenant_isolation.py
==============================
Integration tests for the Multi-Tenant RAG Service.

These tests run against a live PostgreSQL instance (the docker-compose DB).
They cover:

  1. Health endpoint reachable and healthy.
  2. Missing X-Tenant-Id header → 400 (fail-closed).
  3. Malformed (non-UUID) X-Tenant-Id → 400 (fail-closed).
  4. Valid tenant can ingest and retrieve its own chunks.
  5. Cross-tenant zero leakage: Tenant B gets zero results for Tenant A's content.
  6. Valid UUID not registered as a tenant → 401.

Environment variables required (defaults match docker-compose):
  DATABASE_URL  postgresql://rag_app:rag_app_pass@localhost:5432/ragdb

Run with:
  pytest -q tests/test_tenant_isolation.py

The seeded tenant UUIDs (00000000-…-0001 and 00000000-…-0002) must exist
in the `tenants` table (created by 01_schema_rls.sql seed section).
"""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from app.main import app
from app import db

# ---------------------------------------------------------------------------
# Constants — match seed data in 01_schema_rls.sql
# ---------------------------------------------------------------------------
TENANT_A = "00000000-0000-0000-0000-000000000001"
TENANT_B = "00000000-0000-0000-0000-000000000002"
TENANT_UNKNOWN = str(uuid.uuid4())  # valid UUID, not in DB

SAMPLE_CONTENT_A = (
    "The rag_app role uses PostgreSQL Row-Level Security to enforce tenant "
    "isolation at the database layer.  Every transaction sets app.tenant_id "
    "as a transaction-local GUC so pooled connections never leak state.  "
    "The HNSW index enables sub-millisecond approximate nearest-neighbour "
    "search across millions of embeddings."
)

SAMPLE_CONTENT_B = (
    "FastAPI provides automatic OpenAPI documentation and async request "
    "handling.  Combined with asyncpg it delivers high-throughput database "
    "access without blocking the event loop.  Pydantic models validate "
    "incoming request bodies at the boundary."
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture(scope="module", autouse=True)
async def setup_pool():
    """Initialise and tear down the DB pool for the entire test module."""
    await db.init_pool()
    yield
    await db.close_pool()


@pytest_asyncio.fixture
async def client():
    """Provide an AsyncClient backed by the ASGI app (no real HTTP port)."""
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

async def ingest(client: AsyncClient, tenant_id: str, title: str, content: str) -> dict:
    resp = await client.post(
        "/ingest",
        json={"title": title, "content": content},
        headers={"X-Tenant-Id": tenant_id},
    )
    assert resp.status_code == 200, f"Ingest failed: {resp.text}"
    return resp.json()


async def query(client: AsyncClient, tenant_id: str, query_text: str, top_k: int = 5) -> dict:
    resp = await client.post(
        "/query",
        json={"query": query_text, "top_k": top_k},
        headers={"X-Tenant-Id": tenant_id},
    )
    assert resp.status_code == 200, f"Query failed: {resp.text}"
    return resp.json()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_health_ok(client: AsyncClient):
    """
    GET /health must return 200 with status=ok when the DB is reachable.
    This test requires docker-compose postgres to be running.
    """
    resp = await client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["db"] == "ok"


@pytest.mark.asyncio
async def test_missing_tenant_header(client: AsyncClient):
    """
    AC-1: POST /ingest without X-Tenant-Id must return 400.
    No DB query should be attempted.
    """
    resp = await client.post(
        "/ingest",
        json={"title": "test", "content": "some content"},
        # intentionally no X-Tenant-Id header
    )
    assert resp.status_code == 400
    assert "Missing" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_missing_tenant_header_query(client: AsyncClient):
    """
    AC-1: POST /query without X-Tenant-Id must return 400.
    """
    resp = await client.post(
        "/query",
        json={"query": "what is RLS?"},
        # no header
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_invalid_uuid_header(client: AsyncClient):
    """
    AC-2: X-Tenant-Id that is not a valid UUID must return 400.
    """
    resp = await client.post(
        "/ingest",
        json={"title": "test", "content": "content"},
        headers={"X-Tenant-Id": "not-a-uuid"},
    )
    assert resp.status_code == 400
    assert "not a valid UUID" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_empty_tenant_header(client: AsyncClient):
    """
    Empty string X-Tenant-Id must return 400.
    """
    resp = await client.post(
        "/query",
        json={"query": "test"},
        headers={"X-Tenant-Id": ""},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_unknown_tenant_returns_401(client: AsyncClient):
    """
    A well-formed UUID that is not in the tenants table must return 401.
    This prevents enumeration: attackers cannot determine whether data
    exists for an unknown tenant.
    """
    resp = await client.post(
        "/ingest",
        json={"title": "test", "content": "content"},
        headers={"X-Tenant-Id": TENANT_UNKNOWN},
    )
    assert resp.status_code == 401
    assert "not found" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_ingest_and_retrieve_own_chunks(client: AsyncClient):
    """
    AC-4: Tenant A ingests content and can retrieve its own chunks.

    Steps:
      1. Ingest SAMPLE_CONTENT_A as Tenant A.
      2. Query with a phrase from that content as Tenant A.
      3. Assert at least one chunk is returned and the answer is not an
         abstain message.
    """
    # Ingest
    ingest_resp = await ingest(
        client, TENANT_A, "RLS Document", SAMPLE_CONTENT_A
    )
    assert ingest_resp["chunk_count"] >= 1

    # Query
    result = await query(client, TENANT_A, "Row-Level Security tenant isolation")

    assert len(result["chunks"]) >= 1, "Tenant A should retrieve its own chunks"
    assert "could not find" not in result["answer"].lower(), (
        "Answer should not abstain when relevant chunks exist"
    )
    # Verify chunk IDs are present in the answer (grounded citation)
    first_chunk_id = result["chunks"][0]["id"]
    assert first_chunk_id[:8] in result["answer"], (
        "Answer must cite the chunk ID"
    )


@pytest.mark.asyncio
async def test_cross_tenant_zero_leakage(client: AsyncClient):
    """
    AC-3 (Critical): Tenant B querying Tenant A's content must receive
    zero chunks and an abstain answer.

    This is the primary RLS correctness test.  If this test fails it means
    tenant data is leaking across the isolation boundary — a critical
    security regression.

    Steps:
      1. Ingest SAMPLE_CONTENT_A as Tenant A (may already be ingested from
         previous test, but we ingest again to be sure).
      2. Query as Tenant B with the EXACT same search phrase.
      3. Assert chunks list is empty.
      4. Assert the answer contains the abstain message.
    """
    # Ensure Tenant A has data
    await ingest(
        client, TENANT_A, "RLS Document (isolation check)", SAMPLE_CONTENT_A
    )

    # Tenant B queries with text that exactly matches Tenant A's content
    result = await query(
        client,
        TENANT_B,
        "Row-Level Security tenant isolation HNSW index",
        top_k=10,
    )

    # --- Critical assertion ---
    assert result["chunks"] == [], (
        "SECURITY VIOLATION: Tenant B received chunks belonging to Tenant A. "
        f"Returned {len(result['chunks'])} chunk(s).  "
        "Check RLS policy on `chunks` table."
    )
    assert "could not find" in result["answer"].lower(), (
        "Answer should abstain when no chunks are returned"
    )


@pytest.mark.asyncio
async def test_tenant_b_retrieves_own_content(client: AsyncClient):
    """
    After cross-tenant isolation is verified, confirm Tenant B can still
    retrieve its own independently ingested content.
    """
    await ingest(client, TENANT_B, "FastAPI Document", SAMPLE_CONTENT_B)

    result = await query(client, TENANT_B, "FastAPI async request handling asyncpg")

    assert len(result["chunks"]) >= 1, "Tenant B should retrieve its own chunks"
    assert "could not find" not in result["answer"].lower()


@pytest.mark.asyncio
async def test_no_cross_contamination_after_both_ingest(client: AsyncClient):
    """
    After both tenants have ingested, each tenant only sees its own data.

    Tenant A searches for Tenant B's content → zero results.
    Tenant B searches for Tenant A's content → zero results.
    """
    # Ensure both have ingested
    await ingest(client, TENANT_A, "Alpha RLS Doc", SAMPLE_CONTENT_A)
    await ingest(client, TENANT_B, "Beta FastAPI Doc", SAMPLE_CONTENT_B)

    # Tenant A looks for Tenant B's content
    result_a = await query(client, TENANT_A, "FastAPI async asyncpg event loop")
    assert result_a["chunks"] == [], (
        f"SECURITY: Tenant A received {len(result_a['chunks'])} chunk(s) from Tenant B"
    )

    # Tenant B looks for Tenant A's content
    result_b = await query(client, TENANT_B, "Row-Level Security HNSW pgvector")
    assert result_b["chunks"] == [], (
        f"SECURITY: Tenant B received {len(result_b['chunks'])} chunk(s) from Tenant A"
    )


# ---------------------------------------------------------------------------
# Unit tests (no DB required)
# ---------------------------------------------------------------------------

def test_stub_embedder_deterministic():
    """StubEmbedder must return the same vector for the same input."""
    from app.rag import StubEmbedder
    emb = StubEmbedder()
    v1 = emb.embed(["hello world"])
    v2 = emb.embed(["hello world"])
    assert v1 == v2, "Stub embedder must be deterministic"


def test_stub_embedder_different_texts():
    """Different texts must produce different vectors."""
    from app.rag import StubEmbedder
    emb = StubEmbedder()
    v1 = emb.embed(["text one"])[0]
    v2 = emb.embed(["text two"])[0]
    assert v1 != v2, "Different texts must produce different embeddings"


def test_stub_embedder_dimension():
    """StubEmbedder must produce exactly 1536-dimensional vectors."""
    from app.rag import StubEmbedder, EMBEDDING_DIM
    emb = StubEmbedder()
    vec = emb.embed(["dimension check"])[0]
    assert len(vec) == EMBEDDING_DIM


def test_chunk_text_basic():
    """chunk_text must split long text into multiple chunks."""
    from app.rag import chunk_text
    long_text = "word " * 300  # 1500 chars
    chunks = chunk_text(long_text, chunk_size=200, chunk_overlap=20)
    assert len(chunks) > 1


def test_chunk_text_overlap():
    """Overlap means consecutive chunks share content."""
    from app.rag import chunk_text
    text = "a" * 600
    chunks = chunk_text(text, chunk_size=200, chunk_overlap=50)
    # second chunk starts at 150, so its first 50 chars match last 50 of first chunk
    assert chunks[0][-50:] == chunks[1][:50]


def test_chunk_text_empty():
    """Empty input returns empty list."""
    from app.rag import chunk_text
    assert chunk_text("") == []
    assert chunk_text("   ") == []


def test_synthesise_abstains_on_empty():
    """synthesise must return an abstain message when chunks is empty."""
    from app.rag import synthesise
    answer = synthesise("any query", [])
    assert "could not find" in answer.lower()


def test_synthesise_cites_chunks():
    """synthesise must include chunk IDs in the answer."""
    from app.rag import synthesise
    chunks = [
        {"id": "abcd1234-0000-0000-0000-000000000000", "content": "relevant text", "distance": 0.1}
    ]
    answer = synthesise("test query", chunks)
    assert "abcd1234" in answer  # first 8 chars of the ID
