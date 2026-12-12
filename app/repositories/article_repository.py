from datetime import datetime
import asyncpg


class ArticleRepository:
    """Database access layer for article operations."""

    def __init__(self, db: asyncpg.Pool | asyncpg.Connection) -> None:
        self._db = db

    async def list_articles(
        self, limit: int = 20, offset: int = 0, category: str | None = None
    ) -> list[dict]:
        """Fetch paginated articles sorted by publication date descending."""
        query = """
            SELECT arxiv_id, title, summary, authors, categories, published_at, updated_at
            FROM articles
            WHERE ($1::text IS NULL OR $1 = ANY(categories))
            ORDER BY published_at DESC
            LIMIT $2 OFFSET $3;
        """
        rows = await self._db.fetch(query, category, limit, offset)
        return [dict(r) for r in rows]

    async def count_articles(self, category: str | None = None) -> int:
        """Count articles matching the same filter used by list_articles."""
        query = """
            SELECT COUNT(*) FROM articles
            WHERE ($1::text IS NULL OR $1 = ANY(categories));
        """
        return await self._db.fetchval(query, category)

    async def get_by_arxiv_id(self, arxiv_id: str) -> dict | None:
        query = """
            SELECT arxiv_id, title, summary, authors, categories, published_at, updated_at
            FROM articles
            WHERE arxiv_id = $1
        """
        row = await self._db.fetchrow(query, arxiv_id)
        return dict(row) if row is not None else None

    async def upsert_article(
        self,
        arxiv_id: str,
        title: str,
        summary: str,
        authors: str,
        categories: list[str],
        published_at: datetime,
        version: int | None,
    ) -> None:
        """Insert a new article or update fields if arxiv_id already exists.

        version is the arXiv version the title and abstract come from, or None
        if unknown. It has no default: an update overwrites the stored version,
        so a caller that forgot it would erase a known version silently.
        """
        query = """
            INSERT INTO articles
                (arxiv_id, title, summary, authors, categories, published_at, version, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
            ON CONFLICT (arxiv_id) DO UPDATE SET
                title = EXCLUDED.title,
                summary = EXCLUDED.summary,
                authors = EXCLUDED.authors,
                categories = EXCLUDED.categories,
                published_at = EXCLUDED.published_at,
                version = EXCLUDED.version,
                updated_at = NOW();
        """
        await self._db.execute(
            query, arxiv_id, title, summary, authors, categories, published_at, version
        )

    async def search_articles(
        self, 
        query: str, 
        limit: int = 20, 
        offset: int = 0,
    ) -> list[dict]:
        sql = """
            SELECT
                arxiv_id,
                ts_rank_cd(search_vector, websearch_to_tsquery('english', $1)) AS rank
            FROM articles
            WHERE search_vector @@ websearch_to_tsquery('english', $1)
            ORDER BY rank DESC, arxiv_id
            LIMIT $2 OFFSET $3;
        """
        rows = await self._db.fetch(sql, query, limit, offset)
        return [dict(r) for r in rows]

    async def count_search_results(self, query: str) -> int:
        """Count articles matching the same full-text query."""
        sql = """
            SELECT COUNT(*) FROM articles
            WHERE search_vector @@ websearch_to_tsquery('english', $1);
        """
        return await self._db.fetchval(sql, query)
    async def fetch_missing_embeddings(self, model_name: str, limit: int) -> list[dict]:
        """Phase 1 — Fetches articles that lack embedding records for the specified model.

        Consuming query behavior: Once written, processed rows automatically exit this
        candidate set in subsequent fetches. Do not use OFFSET.
        """
        query = """
            SELECT a.arxiv_id, a.title, a.summary
            FROM articles a
            LEFT JOIN article_embeddings e
                ON e.arxiv_id = a.arxiv_id AND e.model_name = $1
            WHERE e.arxiv_id IS NULL
            LIMIT $2;
        """
        rows = await self._db.fetch(query, model_name, limit)
        return [dict(r) for r in rows]

    async def fetch_existing_embeddings(
        self, 
        model_name: str, 
        limit: int, 
        offset: int,
    ) -> list[dict]:
        """Phase 2 — Fetches existing article embedding records along with their stored hashes.

        Non-consuming query behavior: Updated rows continue to satisfy the query condition
        and remain in the dataset. Pagination via OFFSET is required.
        """
        query = """
            SELECT a.arxiv_id, a.title, a.summary, e.content_hash AS stored_hash
            FROM articles a
            JOIN article_embeddings e
                ON e.arxiv_id = a.arxiv_id AND e.model_name = $1
            ORDER BY a.arxiv_id
            LIMIT $2 OFFSET $3;
        """
        rows = await self._db.fetch(query, model_name, limit, offset)
        return [dict(r) for r in rows]

    async def upsert_embeddings(
        self,
        model_name: str,
        rows: list[tuple[str, str, list[float]]],
    ) -> None:
        """Upserts a batch of embedding records. `rows` expects tuples of (arxiv_id, content_hash, embedding).

        This method does not manage transaction boundaries; callers control transaction scoping
        for atomic writes.
        """
        query = """
            INSERT INTO article_embeddings (arxiv_id, model_name, content_hash, embedding, updated_at)
            VALUES ($1, $2, $3, $4, NOW())
            ON CONFLICT (arxiv_id, model_name) DO UPDATE SET
                content_hash = EXCLUDED.content_hash,
                embedding = EXCLUDED.embedding,
                updated_at = NOW();
        """
        await self._db.executemany(
            query,
            [(arxiv_id, model_name, content_hash, vector) for arxiv_id, content_hash, vector in rows],
        )

    async def count_missing_embeddings(
        self, model_name: str
    ) -> int:
        """Returns the total number of articles missing embeddings for the target model."""
        query = """
            SELECT COUNT(*)
            FROM articles a
            LEFT JOIN article_embeddings e
                ON e.arxiv_id = a.arxiv_id AND e.model_name = $1
            WHERE e.arxiv_id IS NULL
        """
        return await self._db.fetchval(query, model_name)

    async def semantic_search(
        self,
        query_vector: list[float],
        model_name: str,
        limit: int,
        offset: int,
    ) -> list[dict]:

        query = """
            SELECT 
                arxiv_id,
                embedding <=> $1 AS distance
            FROM article_embeddings
            WHERE model_name = $2
            ORDER BY distance ASC, arxiv_id
            LIMIT $3 OFFSET $4;
        """

        rows = await self._db.fetch(query, query_vector, model_name, limit, offset)
        return [dict(row) for row in rows]

    async def count_embedded_articles(self, model_name: str) -> int:

        query = """
            SELECT COUNT(*)
            FROM article_embeddings
            WHERE model_name = $1
        """

        return await self._db.fetchval(query, model_name)

    async def get_by_ids(self, arxiv_ids: list[str]) -> list[dict]:
            """Fetch articles for a set of ids in a single round-trip.

            Row order is UNSPECIFIED and does not follow `arxiv_ids`. Do not
            render these rows as a ranked list. Build a lookup from the result
            and re-order using the ranking you already hold.

            Ids with no matching row are omitted; the caller decides whether
            that is an error.
            """
            if not arxiv_ids:
                return []

            query = """
            SELECT arxiv_id, title
            FROM articles
            WHERE arxiv_id = ANY($1);
            """

            rows = await self._db.fetch(query, arxiv_ids)
            return [dict(row) for row in rows]

    # Full-text acquisition: the population a sample is drawn from, the
    # version each article is fixed to, and the raw snapshots already held.

    async def list_article_ids(self) -> list[str]:
        """Every article id, sorted."""
        rows = await self._db.fetch("SELECT arxiv_id FROM articles ORDER BY arxiv_id;")
        return [row["arxiv_id"] for row in rows]

    async def fetch_versions(self, arxiv_ids: list[str]) -> dict[str, int | None]:
        """The stored version of each given article; None where it is unknown.

        Ids with no matching row are omitted.
        """
        if not arxiv_ids:
            return {}
        query = """
            SELECT arxiv_id, version
            FROM articles
            WHERE arxiv_id = ANY($1);
        """
        rows = await self._db.fetch(query, arxiv_ids)
        return {row["arxiv_id"]: row["version"] for row in rows}

    async def fetch_snapshot_keys(self, arxiv_ids: list[str]) -> set[tuple[str, int, str]]:
        """(arxiv_id, version, format) of every snapshot held for the given articles."""
        if not arxiv_ids:
            return set()
        query = """
            SELECT arxiv_id, version, format
            FROM article_snapshots
            WHERE arxiv_id = ANY($1);
        """
        rows = await self._db.fetch(query, arxiv_ids)
        return {(row["arxiv_id"], row["version"], row["format"]) for row in rows}

    async def fetch_snapshot_content(
        self, arxiv_id: str, version: int, format: str
    ) -> bytes | None:
        """The stored content of one unit, or None when arXiv has none in that format.

        A unit without a row has no answer yet: the run that fetches it stopped
        or failed. That is not "arXiv has none", so it raises LookupError
        instead of returning None.
        """
        query = """
            SELECT content
            FROM article_snapshots
            WHERE arxiv_id = $1 AND version = $2 AND format = $3;
        """
        row = await self._db.fetchrow(query, arxiv_id, version, format)
        if row is None:
            raise LookupError(f"{arxiv_id}v{version} has no {format} row yet")
        return row["content"]

    async def insert_snapshot(
        self,
        *,
        arxiv_id: str,
        version: int,
        format: str,
        outcome: str,
        requested_url: str,
        final_url: str,
        status_code: int,
        content_type: str | None,
        etag: str | None,
        last_modified: str | None,
        content: bytes | None,
        content_sha256: str | None,
        fetched_at: datetime,
    ) -> None:
        """Store one snapshot in a single INSERT.

        No ON CONFLICT: a unit is fetched only when no row holds it, so a second
        row for the same (arxiv_id, version, format) is a bug and must fail.
        """
        query = """
            INSERT INTO article_snapshots (
                arxiv_id, version, format, outcome, requested_url, final_url,
                status_code, content_type, etag, last_modified, content,
                content_sha256, fetched_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13);
        """
        await self._db.execute(
            query,
            arxiv_id,
            version,
            format,
            outcome,
            requested_url,
            final_url,
            status_code,
            content_type,
            etag,
            last_modified,
            content,
            content_sha256,
            fetched_at,
        )
