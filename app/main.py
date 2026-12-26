"""
app/main.py — FastAPI application: endpoints and tenant middleware.

Endpoints
---------
  GET  /health    — liveness + DB connectivity check
  POST /ingest    — chunk, embed, and store a document for the active tenant
  POST /query     — embed, retrieve, and synthesise an answer for the active tenant

Security
--------
TenantMiddleware intercepts every request (except /health):
  1. Reads X-Tenant-Id header.
  2. Validates it is a well-formed UUID v4 — returns 400 otherwise.
  3. Verifies the tenant exists in the `tenants` table — returns 401 otherwise.
  4. Stores the UUID in request.state.tenant_id for downstream handlers.

The middleware is intentionally strict: fail-closed is safer than fail-open.
"""

from __future__ import annotations

import logging
import time
import uuid as uuid_mod
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware

from app import db, rag

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format='{"time":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Lifespan (startup / shutdown)
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_pool()
    logger.info("Application started")
    yield
    await db.close_pool()
    logger.info("Application stopped")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Multi-Tenant RAG Service",
    description="Production-ready RAG with PostgreSQL Row-Level Security isolation.",
    version="1.0.0",
    lifespan=lifespan,
)

# Allow the UI (served from any localhost port) to call the API
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],          # dev only — tighten to specific origin in production
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Tenant Middleware
# ---------------------------------------------------------------------------

SKIP_TENANT_VALIDATION = {"/health", "/docs", "/openapi.json", "/redoc"}


class TenantMiddleware(BaseHTTPMiddleware):
    """
    Validates X-Tenant-Id on every request except the skip-list above.

    Returns:
      400  if header is missing or not a valid UUID
      401  if the UUID is valid but not in the tenants table
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        # Skip validation for utility endpoints
        if path in SKIP_TENANT_VALIDATION:
            return await call_next(request)

        raw = request.headers.get("X-Tenant-Id", "").strip()

        # --- 1. Present and valid UUID? ---
        if not raw:
            return JSONResponse(
                status_code=400,
                content={"detail": "Missing X-Tenant-Id header"},
            )

        try:
            tenant_id = uuid_mod.UUID(raw)
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"detail": f"X-Tenant-Id is not a valid UUID: {raw!r}"},
            )

        # --- 2. Exists in DB? ---
        # We use a brief check without tenant-scoped RLS (tenants table is not RLS-protected)
        try:
            pool = db.get_pool()
            async with pool.acquire() as conn:
                exists = await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM tenants WHERE id = $1)",
                    tenant_id,
                )
        except Exception as exc:  # noqa: BLE001
            logger.error("DB error during tenant validation: %s", exc)
            return JSONResponse(
                status_code=503,
                content={"detail": "Database unavailable"},
            )

        if not exists:
            return JSONResponse(
                status_code=401,
                content={"detail": f"Tenant not found: {tenant_id}"},
            )

        request.state.tenant_id = tenant_id
        return await call_next(request)


app.add_middleware(TenantMiddleware)


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class IngestRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=500)
    content: str = Field(..., min_length=1)
    source_uri: Optional[str] = Field(None, max_length=2000)
    chunk_size: int = Field(512, ge=64, le=4096)
    chunk_overlap: int = Field(64, ge=0, le=512)


class IngestResponse(BaseModel):
    document_id: str
    chunk_count: int


class QueryRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    top_k: int = Field(5, ge=1, le=20)


class ChunkResult(BaseModel):
    id: str
    content: str
    distance: float


class QueryResponse(BaseModel):
    chunks: list[ChunkResult]
    answer: str


class HealthResponse(BaseModel):
    status: str
    db: str


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health", response_model=HealthResponse)
async def health():
    """
    Liveness + DB readiness check.
    Returns 200 when healthy, 503 when DB is unreachable.
    Does NOT require X-Tenant-Id.
    """
    db_status = await db.db_ping()
    overall = "ok" if db_status == "ok" else "degraded"
    status_code = 200 if overall == "ok" else 503
    return JSONResponse(
        status_code=status_code,
        content={"status": overall, "db": db_status},
    )


@app.post("/ingest", response_model=IngestResponse)
async def ingest(request: Request, body: IngestRequest):
    """
    Chunk, embed, and persist a document for the authenticated tenant.

    Steps:
      1. Split body.content into overlapping chunks.
      2. Embed all chunks in one batched call.
      3. Insert a `documents` row and all `chunks` rows inside a single
         tenant-scoped transaction.

    The transaction-scoped set_config call in db.get_conn activates RLS
    before any INSERT, so the rows are automatically scoped to the tenant.
    """
    tenant_id: uuid_mod.UUID = request.state.tenant_id
    t0 = time.monotonic()

    # --- Chunk ---
    chunks_text = rag.chunk_text(
        body.content,
        chunk_size=body.chunk_size,
        chunk_overlap=body.chunk_overlap,
    )
    if not chunks_text:
        raise HTTPException(status_code=422, detail="Content produced zero chunks after splitting.")

    # --- Embed ---
    try:
        vectors = rag.embed_texts(chunks_text)
    except Exception as exc:
        logger.error("Embedding failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"Embedding error: {exc}") from exc

    # --- Persist ---
    async with db.get_conn(tenant_id) as conn:
        # Insert document
        doc_id = await conn.fetchval(
            """
            INSERT INTO documents (tenant_id, title, source_uri)
            VALUES ($1, $2, $3)
            RETURNING id
            """,
            tenant_id,
            body.title,
            body.source_uri,
        )

        # Bulk insert chunks
        rows = [
            (
                doc_id,                             # document_id
                tenant_id,                          # tenant_id
                text,                               # content
                rag._encode_vector_param(vec),      # embedding as text literal
                idx,                                # chunk_index
            )
            for idx, (text, vec) in enumerate(zip(chunks_text, vectors))
        ]

        await conn.executemany(
            """
            INSERT INTO chunks (document_id, tenant_id, content, embedding, chunk_index)
            VALUES ($1, $2, $3, $4::vector, $5)
            """,
            rows,
        )

    elapsed = time.monotonic() - t0
    logger.info(
        '{"event":"ingest","tenant":"…%s","doc_id":"%s","chunks":%d,"latency_ms":%.1f}',
        str(tenant_id)[-8:],
        str(doc_id),
        len(chunks_text),
        elapsed * 1000,
    )

    return IngestResponse(document_id=str(doc_id), chunk_count=len(chunks_text))


@app.post("/query", response_model=QueryResponse)
async def query(request: Request, body: QueryRequest):
    """
    Retrieve top-k chunks and synthesise a grounded answer for the tenant.

    The retrieval query runs inside a tenant-scoped transaction.
    RLS ensures only the calling tenant's chunks are visible — no WHERE
    clause for tenant_id is added in Python code.
    """
    tenant_id: uuid_mod.UUID = request.state.tenant_id
    t0 = time.monotonic()

    # --- Embed query ---
    try:
        [query_vector] = rag.embed_texts([body.query])
    except Exception as exc:
        logger.error("Query embedding failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"Embedding error: {exc}") from exc

    # --- Retrieve ---
    async with db.get_conn(tenant_id) as conn:
        raw_chunks = await rag.retrieve(conn, query_vector, top_k=body.top_k)

    # --- Synthesise ---
    answer = rag.synthesise(body.query, raw_chunks)

    elapsed = time.monotonic() - t0
    logger.info(
        '{"event":"query","tenant":"…%s","chunks_returned":%d,"latency_ms":%.1f}',
        str(tenant_id)[-8:],
        len(raw_chunks),
        elapsed * 1000,
    )

    return QueryResponse(
        chunks=[ChunkResult(**c) for c in raw_chunks],
        answer=answer,
    )
