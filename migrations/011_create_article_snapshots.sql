-- Raw full-text content as arXiv served it: one row per article, version and
-- format. A row records a definite answer from arXiv: the content, or that
-- this version has no content in this format. A request that failed for
-- another reason leaves no row, so a later run tries it again.
CREATE TABLE article_snapshots (
    -- No ON DELETE CASCADE: deleting an article must not silently discard
    -- content that took a rate-limited crawl to collect.
    arxiv_id VARCHAR(50) NOT NULL REFERENCES articles (arxiv_id),
    version SMALLINT NOT NULL CHECK (version >= 1),
    format TEXT NOT NULL CHECK (format IN ('html', 'pdf', 'source')),
    outcome TEXT NOT NULL,
    requested_url TEXT NOT NULL,
    final_url TEXT NOT NULL,
    status_code SMALLINT NOT NULL,
    content_type TEXT,
    -- As received, quotes and all: arXiv compares them byte for byte.
    etag TEXT,
    last_modified TEXT,
    content BYTEA,
    content_sha256 VARCHAR(64),
    -- Set by the caller's clock, not by the database.
    fetched_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (arxiv_id, version, format),
    CONSTRAINT article_snapshots_outcome_matches_content CHECK (
        (outcome = 'ok' AND content IS NOT NULL AND content_sha256 IS NOT NULL)
        OR (outcome = 'not_available' AND content IS NULL AND content_sha256 IS NULL)
    )
);
