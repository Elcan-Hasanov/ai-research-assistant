"""Write the corpus's identity: every article id with the version its row holds.

From the repo root:
    python -m scripts.export_corpus_snapshot evaluation/corpus_2026-11-23.tsv

With the versions, the corpus can be fetched again from arXiv as it is now:
the API answers an id with a version suffix (2608.01247v1) with that
version. The export refuses while any article has no version, since such a
list could not bring that article's text back.
"""

import argparse
import asyncio
import logging
from pathlib import Path

from app.core.database import create_script_pool
from app.repositories.article_repository import ArticleRepository

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    force=True,
)
logger = logging.getLogger(__name__)

HEADER = "arxiv_id\tversion"


async def main() -> int:
    parser = argparse.ArgumentParser(description="Write every article id with its version.")
    parser.add_argument(
        "output", type=Path, help="the file to write, e.g. evaluation/corpus_2026-11-23.tsv"
    )
    args = parser.parse_args()

    pool = await create_script_pool()
    try:
        repository = ArticleRepository(pool)
        article_ids = await repository.list_article_ids()
        versions = await repository.fetch_versions(article_ids)
    finally:
        await pool.close()

    unversioned = [arxiv_id for arxiv_id in article_ids if versions[arxiv_id] is None]
    if unversioned:
        logger.error(
            "%d articles have no version; run scripts.resolve_article_versions first",
            len(unversioned),
        )
        return 1

    lines = [HEADER] + [f"{arxiv_id}\t{versions[arxiv_id]}" for arxiv_id in article_ids]
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info("Wrote %d articles to %s", len(article_ids), args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
