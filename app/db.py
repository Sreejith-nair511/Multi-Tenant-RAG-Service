"""
app/db.py — Connection pool + tenant-scoped transaction helper.

Security contract
-----------------
Every database transaction must call set_tenant_context() before any
DML or SELECT on `documents` or `chunks`.  The function sets
app.tenant_id as a transaction-local GUC (SET LOCAL equivalent via the
third argument `true` in set_config).  When the transaction ends
(COMMIT or ROLLBACK) PostgreSQL automatically resets the GUC, so a
pooled connection can never carry a stale tenant ID into the next
request.

If tenant_id is missing or not a valid UUID this module raises
ValueError immediately — the FastAPI middleware catches this before
any connection is acquired, but the double-check here is intentional
belt-and-suspenders.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level pool (initialised once at startup, torn down at shutdown)
# ---------------------------------------------------------------------------
_pool: asyncpg.Pool | None = None


def _get_dsn() -> str:
    """
    Build DSN from DATABASE_URL env var or individual PG* vars.
    DATABASE_URL takes precedence.

    Expected format: postgresql://rag_app:rag_app_pass@localhost:5432/ragdb
    """
    url = os.getenv("DATABASE_URL")
    if url:
        return url
    host = os.getenv("PGHOST", "localhost")
    port = os.getenv("PGPORT", "5432")
    user = os.getenv("PGUSER", "rag_app")
    password = os.getenv("PGPASSWORD", "rag_app_pass")
    dbname = os.getenv("PGDATABASE", "ragdb")
    return f"postgresql://{user}:{password}@{host}:{port}/{dbname}"


async def init_pool() -> None:
    """
    Create the global connection pool.  Call once from FastAPI startup.

    asyncpg registers the pgvector codec automatically when it encounters
    the `vector` type, but we still need to tell it the OID.  We use the
    `init` callback to register a simple text-passthrough codec so that
    embedding vectors are exchanged as plain Python lists via json-style
    strings — no extra package required.
    """
    global _pool

    async def _init_conn(conn: asyncpg.Connection) -> None:
        # Register vector type as text so we can send/receive '[…]' strings.
        await conn.execute("SET search_path TO public")
        await conn.set_type_codec(
            "vector",
            encoder=_encode_vector,
            decoder=_decode_vector,
            schema="public",
            format="text",
        )

    _pool = await asyncpg.create_pool(
        dsn=_get_dsn(),
        min_size=2,
        max_size=10,
        init=_init_conn,
        command_timeout=30,
    )
    logger.info("Database pool created (min=2, max=10)")


async def close_pool() -> None:
    """Drain the pool gracefully.  Call from FastAPI shutdown."""
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
        logger.info("Database pool closed")


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("Database pool is not initialised.  Call init_pool() first.")
    return _pool


# ---------------------------------------------------------------------------
# Vector type codec helpers
# ---------------------------------------------------------------------------

def _encode_vector(value: list[float]) -> str:
    """Encode a Python list of floats to pgvector text format: '[1.0,2.0,…]'."""
    return "[" + ",".join(str(float(v)) for v in value) + "]"


def _decode_vector(value: str) -> list[float]:
    """Decode pgvector text format back to a Python list of floats."""
    return [float(v) for v in value.strip("[]").split(",")]


# ---------------------------------------------------------------------------
# Tenant-scoped transaction context manager
# ---------------------------------------------------------------------------

@asynccontextmanager
async def get_conn(tenant_id: str | UUID):
    """
    Async context manager that:
      1. Validates tenant_id is a well-formed UUID (raises ValueError otherwise).
      2. Acquires a connection from the pool.
      3. Begins a transaction.
      4. Calls set_config('app.tenant_id', <uuid_str>, true) so RLS is active.
      5. Yields the connection for the caller to use.
      6. Commits on clean exit; rolls back on any exception.

    Usage
    -----
    async with get_conn(tenant_id) as conn:
        rows = await conn.fetch("SELECT id, content FROM chunks LIMIT 5")

    Security note
    -------------
    The third argument `true` in set_config makes the setting
    *transaction-local*.  PostgreSQL resets it when the transaction ends,
    regardless of pool reuse.  This is the core mechanism that prevents
    tenant ID leakage across pooled connections.
    """
    # --- validation (fail-closed) ------------------------------------------
    if tenant_id is None:
        raise ValueError("tenant_id must not be None")

    try:
        tid = UUID(str(tenant_id))  # normalises both str and UUID input
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"Invalid tenant_id — not a valid UUID: {tenant_id!r}") from exc

    tid_str = str(tid)

    # --- acquire connection and run transaction ----------------------------
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # SET LOCAL equivalent: third arg = true means transaction-local
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)",
                tid_str,
            )
            logger.debug("Tenant context set: …%s", tid_str[-8:])
            yield conn
            # transaction commits here on clean exit
            # asyncpg rolls back automatically on exception


# ---------------------------------------------------------------------------
# Health-check helper (no tenant context required)
# ---------------------------------------------------------------------------

async def db_ping() -> str:
    """
    Returns 'ok' if the pool can run a trivial query, or an error message.
    Does NOT set tenant context — only used for /health.
    """
    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return f"error: {exc}"
