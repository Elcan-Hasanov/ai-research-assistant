"""Fix the version of every article that has none, and add articles by id.

From the repo root:
    python -m scripts.resolve_article_versions --plan        # counts only; no network, no writes
    python -m scripts.resolve_article_versions --add 2608.01247 2607.21861

Each row is rewritten from the API entry of its latest version, so its title
and abstract are that version's text. Running the command again resolves
only what is still missing.
"""

import argparse
import asyncio
import logging
import math

from app.core.database import create_script_pool
from app.repositories.article_repository import ArticleRepository
from indexing.acquisition_fetcher import (
    API_BATCH_SIZE,
    MIN_INTERVAL_SECONDS,
    Fetcher,
    PoliteGate,
    RunStopped,
    create_client,
    resolve_versions,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    force=True,
)
logger = logging.getLogger(__name__)
# httpx logs every request at INFO; the run logs each API batch itself.
logging.getLogger("httpx").setLevel(logging.WARNING)


async def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve article versions from the arXiv API.")
    parser.add_argument(
        "--add", nargs="+", default=[], metavar="ARXIV_ID", help="ids to add to the corpus"
    )
    parser.add_argument(
        "--plan", action="store_true", help="print what a run would request, then stop"
    )
    args = parser.parse_args()

    pool = await create_script_pool()
    try:
        repository = ArticleRepository(pool)
        article_ids = await repository.list_article_ids()
        versions = await repository.fetch_versions(article_ids)
        unversioned = [arxiv_id for arxiv_id in article_ids if versions[arxiv_id] is None]
        new_ids = sorted(set(args.add) - set(article_ids))
        to_resolve = unversioned + new_ids
        logger.info(
            "Plan: %d articles without a version, %d new ids to add, %d API requests",
            len(unversioned), len(new_ids), math.ceil(len(to_resolve) / API_BATCH_SIZE),
        )
        if args.plan or not to_resolve:
            return 0

        async with create_client() as client:
            fetcher = Fetcher(client, PoliteGate(MIN_INTERVAL_SECONDS))
            try:
                resolved = await resolve_versions(repository, fetcher, to_resolve)
            except RunStopped as exc:
                logger.error("Stopped: %s. Run the same command again later.", exc)
                return 1

        unresolved = [arxiv_id for arxiv_id in to_resolve if arxiv_id not in resolved]
        logger.info("Done: %d resolved, %d unresolved", len(resolved), len(unresolved))
        if unresolved:
            logger.warning("Unresolved: %s", " ".join(unresolved))
            return 1
        return 0
    finally:
        await pool.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
