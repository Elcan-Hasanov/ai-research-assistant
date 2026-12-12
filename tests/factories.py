"""Helpers for inserting rows into the test database.

All writes occur within the caller's active transaction and are rolled back
when the test finishes.
"""

import hashlib
from datetime import datetime, timezone

import asyncpg


DEFAULT_PUBLISHED_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)

FAKE_CONTENT_HASH = "0" * 64

STORED_CONTENT = b"synthetic content stored by an earlier run"


async def insert_article(
    conn: asyncpg.Connection,
    arxiv_id: str,
    title: str,
    summary: str | None = None,
    authors: str = "A. Author, B. Author",
    categories: list[str] | None = None,
    published_at: datetime | None = None,
    version: int | None = None,
) -> None:
    await conn.execute(
        """
        INSERT INTO articles
            (arxiv_id, title, summary, authors, categories, published_at, version, updated_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, NOW());
        """,
        arxiv_id,
        title,
        summary,
        authors,
        categories if categories is not None else [],
        published_at if published_at is not None else DEFAULT_PUBLISHED_AT,
        version,
    )


async def insert_embedding(
    conn: asyncpg.Connection,
    arxiv_id: str,
    model_name: str,
    vector: list[float],
    content_hash: str = FAKE_CONTENT_HASH,
) -> None:
    await conn.execute(
        """
        INSERT INTO article_embeddings
            (arxiv_id, model_name, content_hash, embedding, updated_at)
        VALUES ($1, $2, $3, $4, NOW());
        """,
        arxiv_id,
        model_name,
        content_hash,
        vector,
    )


async def insert_snapshot(
    conn: asyncpg.Connection,
    arxiv_id: str,
    version: int,
    format: str,
    outcome: str = "ok",
) -> None:
    """A unit as an earlier run left it.

    An "ok" unit holds STORED_CONTENT; a "not_available" one holds nothing,
    as when arXiv answered 404.
    """
    content = STORED_CONTENT if outcome == "ok" else None
    await conn.execute(
        """
        INSERT INTO article_snapshots (
            arxiv_id, version, format, outcome, requested_url, final_url,
            status_code, content, content_sha256, fetched_at
        )
        VALUES ($1, $2, $3, $4, 'https://export.arxiv.org/stored-earlier',
                'https://export.arxiv.org/stored-earlier', $5, $6, $7, $8);
        """,
        arxiv_id,
        version,
        format,
        outcome,
        200 if content is not None else 404,
        content,
        hashlib.sha256(content).hexdigest() if content is not None else None,
        datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc),
    )
