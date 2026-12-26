"""
app/rag.py — Pluggable embedding, chunking, retrieval, and answer synthesis.

Embedding providers
-------------------
The `Embedder` protocol defines a single method: embed(texts) -> list[list[float]].
Two implementations are included:

  StubEmbedder  — deterministic, offline, zero-cost.  Uses SHA-256 of the
                  text to seed a reproducible unit vector of 1536 dimensions.
                  Perfect for tests and local dev without API keys.

  OpenAIEmbedder — calls text-embedding-3-small (1536 dims).  Activated when
                   EMBEDDING_PROVIDER=openai and OPENAI_API_KEY is set.

Swap the provider by changing the EMBEDDING_PROVIDER env var.  No code change
required.

Chunking
--------
Simple character-window chunker with overlap.  For production, swap in a
sentence-boundary splitter (e.g. spaCy or nltk.sent_tokenize).

Retrieval
---------
Runs a parameterised cosine-distance query inside the caller-supplied
tenant-scoped connection.  RLS does the isolation — no WHERE tenant_id
clause is added in Python (the DB enforces it regardless).

Synthesis
---------
Grounded answer builder.  Only information from retrieved chunks may appear
in the answer.  When no chunks are returned the answer explicitly abstains.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import struct
from typing import Protocol, runtime_checkable

import asyncpg

logger = logging.getLogger(__name__)

EMBEDDING_DIM = 1536  # must match vector(1536) in schema


# =============================================================================
# Embedder Protocol + implementations
# =============================================================================

@runtime_checkable
class Embedder(Protocol):
    """Any class with this method is a valid embedder."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        """
        Embed a list of texts.  Returns one vector per input text.
        Each vector is a list of EMBEDDING_DIM floats (L2-normalised).
        """
        ...


class StubEmbedder:
    """
    Deterministic offline embedder for tests and local development.

    Algorithm
    ---------
    1. SHA-256 hash the text (UTF-8).
    2. Treat the 32 bytes as 8 × float32 values.
    3. Tile to 1536 dimensions (192 × 8 = 1536).
    4. L2-normalise the vector so cosine distance works correctly.

    Two different texts will produce different vectors.  The same text
    always produces the same vector.  Vectors are NOT semantically
    meaningful — do not use this in production.
    """

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    @staticmethod
    def _embed_one(text: str) -> list[float]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()  # 32 bytes
        # Unpack as 8 little-endian float32 values
        base = list(struct.unpack_from("<8f", digest))
        # Tile to 1536 dims
        repeats = EMBEDDING_DIM // len(base)         # 192
        remainder = EMBEDDING_DIM % len(base)         # 0
        vec = base * repeats + base[:remainder]
        # L2-normalise
        magnitude = math.sqrt(sum(v * v for v in vec))
        if magnitude == 0:
            return [0.0] * EMBEDDING_DIM
        return [v / magnitude for v in vec]


class OpenAIEmbedder:
    """
    Real embedder using OpenAI text-embedding-3-small (1536 dims).

    Requires: OPENAI_API_KEY env var.
    Install: pip install openai
    """

    def __init__(self) -> None:
        try:
            import openai  # noqa: PLC0415
        except ImportError as exc:
            raise ImportError(
                "openai package is required for OpenAIEmbedder.  "
                "Run: pip install openai"
            ) from exc
        self._client = openai.OpenAI(api_key=os.environ["OPENAI_API_KEY"])
        self._model = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")

    def embed(self, texts: list[str]) -> list[list[float]]:
        response = self._client.embeddings.create(
            model=self._model,
            input=texts,
        )
        return [item.embedding for item in response.data]


def get_embedder() -> Embedder:
    """
    Factory function — reads EMBEDDING_PROVIDER env var.
    Default: 'stub'.  Set to 'openai' for production.
    """
    provider = os.getenv("EMBEDDING_PROVIDER", "stub").lower()
    if provider == "openai":
        logger.info("Using OpenAIEmbedder (model=%s)", os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small"))
        return OpenAIEmbedder()
    logger.info("Using StubEmbedder (deterministic offline mode)")
    return StubEmbedder()


# Singleton — created once at import time, reused across requests
_embedder: Embedder = get_embedder()


# =============================================================================
# Chunker
# =============================================================================

def chunk_text(
    text: str,
    chunk_size: int = 512,
    chunk_overlap: int = 64,
) -> list[str]:
    """
    Split `text` into overlapping character windows.

    Parameters
    ----------
    text          : source document content
    chunk_size    : maximum characters per chunk
    chunk_overlap : characters shared between consecutive chunks (must be < chunk_size)

    Returns a list of non-empty string chunks.  For very short texts the
    list may contain a single element.

    Design note
    -----------
    Character-window chunking is simple and predictable.  For better
    semantic coherence in production, replace with a sentence splitter:

        from nltk.tokenize import sent_tokenize
        sentences = sent_tokenize(text)
        # then pack sentences up to chunk_size characters

    The interface (returns list[str]) is identical, so swapping is non-breaking.
    """
    if chunk_overlap >= chunk_size:
        raise ValueError(f"chunk_overlap ({chunk_overlap}) must be less than chunk_size ({chunk_size})")

    text = text.strip()
    if not text:
        return []

    chunks: list[str] = []
    start = 0
    step = chunk_size - chunk_overlap

    while start < len(text):
        end = start + chunk_size
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        start += step

    return chunks


# =============================================================================
# Retrieval
# =============================================================================

async def retrieve(
    conn: asyncpg.Connection,
    query_vector: list[float],
    top_k: int = 5,
) -> list[dict]:
    """
    Return the top-k chunks by cosine similarity to query_vector.

    The query runs inside the tenant-scoped transaction (conn was obtained
    from db.get_conn).  RLS on the chunks table enforces tenant isolation
    — no WHERE tenant_id clause is written here, by design.

    Returns a list of dicts with keys: id, content, distance.
    Distance is in [0, 2] where 0 = identical direction.

    HNSW index usage
    ----------------
    asyncpg serialises the vector as text '[…]' via the codec in db.py.
    The cast `$1::vector` tells PostgreSQL the type, enabling the HNSW
    index.  Run EXPLAIN ANALYZE to verify the index is used.
    """
    rows = await conn.fetch(
        """
        SELECT
            id::text,
            content,
            (embedding <=> $1::vector)::float8 AS distance
        FROM chunks
        ORDER BY embedding <=> $1::vector
        LIMIT $2
        """,
        _encode_vector_param(query_vector),
        top_k,
    )
    return [dict(row) for row in rows]


def _encode_vector_param(vec: list[float]) -> str:
    """Encode a float list to pgvector text literal for use in queries."""
    return "[" + ",".join(str(float(v)) for v in vec) + "]"


# =============================================================================
# Synthesis
# =============================================================================

def synthesise(query: str, chunks: list[dict]) -> str:
    """
    Build a grounded answer from retrieved chunks.

    Rules (enforced in code, not just by prompt):
    - Only information present in `chunks` may appear in the answer.
    - Every factual sentence must cite the chunk ID(s) it draws from.
    - If chunks is empty, return a standard abstain message.
    - No external knowledge, no hallucination.

    For a production system replace this rule-based builder with an LLM
    call that receives the chunks as the only knowledge source (system
    prompt: "Answer ONLY from the provided context.  Cite chunk IDs.").
    The return type (plain string) is unchanged.
    """
    if not chunks:
        return (
            "I could not find any relevant information in the knowledge base "
            "for your query.  Please try rephrasing or check that the relevant "
            "documents have been ingested."
        )

    # Build a simple extractive summary: list each chunk's content with its ID
    lines = [f"Based on {len(chunks)} retrieved chunk(s):\n"]
    for i, chunk in enumerate(chunks, 1):
        cid = chunk["id"]
        content = chunk["content"]
        dist = chunk.get("distance", 0.0)
        lines.append(
            f"[{i}] Chunk {cid[:8]}… (distance={dist:.4f}):\n"
            f"    {content[:300]}{'…' if len(content) > 300 else ''}"
        )

    lines.append(
        f"\nAnswer: The retrieved context addresses \"{query}\".  "
        "See cited chunks above for source details.  "
        f"Chunk IDs cited: {', '.join(c['id'] for c in chunks)}."
    )
    return "\n".join(lines)


# =============================================================================
# Convenience wrapper used by the ingest endpoint
# =============================================================================

def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed a list of texts using the configured embedder."""
    return _embedder.embed(texts)
