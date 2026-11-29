"""Fetch the raw full text of a representative sample of the corpus.

From the repo root:
    python -m scripts.fetch_fulltext --plan    # what a run would request; no network, no writes
    python -m scripts.fetch_fulltext           # fetch

The sample is drawn from the articles table with the seed and size given,
plus the known-item targets. An interrupted run is resumed by running the
same command again: only the units no stored row holds are requested.
Growing --size keeps the sample drawn so far and adds to it.
"""

import argparse
import asyncio
import logging

from app.core.database import create_script_pool
from app.repositories.article_repository import ArticleRepository
from indexing.acquisition_fetcher import (
    MIN_INTERVAL_SECONDS,
    Fetcher,
    PoliteGate,
    SnapshotOutcome,
    acquire,
    create_client,
)
from indexing.acquisition_policy import missing_units, select_sample

# The one list of known-item targets lives with the measurement that uses
# it. Importing it loads that script's embedding stack, a few seconds that
# keep two copies of the list from drifting apart.
from scripts.compare_retrieval import KNOWN_TARGETS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    force=True,
)
logger = logging.getLogger(__name__)
# httpx logs every request at INFO; the run logs each unit itself.
logging.getLogger("httpx").setLevel(logging.WARNING)

# The sample is reproduced from these two values on every run, so a resumed
# run asks for the same articles. Recorded in docs/decisions/v5.0.md.
DEFAULT_SEED = 20261118
DEFAULT_SIZE = 100


async def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch raw arXiv full text for a sample.")
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument(
        "--plan", action="store_true", help="print what a run would request, then stop"
    )
    args = parser.parse_args()

    pool = await create_script_pool()
    try:
        repository = ArticleRepository(pool)
        targets = sorted(set(KNOWN_TARGETS.values()))
        random_ids, extra_ids = select_sample(
            await repository.list_article_ids(), args.size, args.seed, targets
        )
        sample_ids = random_ids + extra_ids
        logger.info(
            "Sample: %d drawn with seed %d, %d targets added",
            len(random_ids), args.seed, len(extra_ids),
        )

        if args.plan:
            versions = await repository.fetch_versions(sample_ids)
            existing = await repository.fetch_snapshot_keys(sample_ids)
            unknown = sum(1 for arxiv_id in sample_ids if versions.get(arxiv_id) is None)
            units = missing_units(sample_ids, versions, existing)
            logger.info(
                "Plan: %d articles need their version resolved; "
                "%d units missing among the %d with a known version",
                unknown, len(units), len(sample_ids) - unknown,
            )
            return 0

        async with create_client() as client:
            fetcher = Fetcher(client, PoliteGate(MIN_INTERVAL_SECONDS))
            summary = await acquire(repository, fetcher, sample_ids)

        logger.info(
            "Done: %d versions resolved, %d units planned, %d stored ok, "
            "%d stored not_available, %d skipped, %d articles unresolved",
            summary.resolved,
            summary.planned_units,
            summary.stored[SnapshotOutcome.OK],
            summary.stored[SnapshotOutcome.NOT_AVAILABLE],
            len(summary.skipped_units),
            len(summary.unresolved),
        )
        if summary.stopped:
            logger.error("Stopped early: %s. Run the same command again later.", summary.stopped)
        elif not summary.complete:
            logger.warning("Incomplete. Run the same command again to retry what was left.")
        return 0 if summary.complete else 1
    finally:
        await pool.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))