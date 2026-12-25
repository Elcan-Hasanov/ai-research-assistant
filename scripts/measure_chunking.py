"""Measure chunking on the full-text sample.

From the repo root, once scripts.fetch_fulltext --every-format has stored the
sample, twice:
    python -m scripts.measure_chunking --review-dir ../v5.4-review/run1
    python -m scripts.measure_chunking --review-dir ../v5.4-review/run2

Every article of the sample is extracted and chunked as the pipeline will,
and the report judges the chunks by R-c1 to R-c5, written before the run in
docs/decisions/v5.0.md. So are the title and abstract of every article in
the corpus, as if none had a text. The drawn articles and the known-item
targets are reported apart, since rates come from the drawn ones alone.

R-c4 compares two runs: both reports must give the same digest. They have to
be separate processes, since Python orders a set of strings differently in
each one. Nothing is written to the database.

The report holds numbers and ids. The cuts to review hold arXiv's text,
which must not enter the repository, so --review-dir has to lie outside it.

Exit code: 0 when R-c1, R-c2 and R-c3 hold; 1 when one does not or a unit of
the sample is not stored; 2 when the review directory is refused.
"""

import argparse
import asyncio
import logging
import random
import statistics
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from app.core.database import create_script_pool
from app.core.embedding import EmbeddingModel, create_embedding_model
from app.repositories.article_repository import ArticleRepository
from indexing.acquisition_policy import missing_units, select_sample
from indexing.chunk_measurement import (
    Cut,
    MeasuredArticle,
    corpus_estimate,
    measure_article,
    over_window,
    run_digest,
)
from indexing.chunking import SPECIAL_TOKENS, Chunk
from indexing.extraction_measurement import check_review_dir

# The sample is fetch_fulltext's: the same targets, seed and size draw the
# same articles. Importing them loads that script's imports as well.
from scripts.compare_retrieval import KNOWN_TARGETS
from scripts.fetch_fulltext import DEFAULT_SEED, DEFAULT_SIZE

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    force=True,
)
logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]

# R-c5: how many cuts between sentences are read by eye, and how many
# characters are shown on each side of one.
CUTS_TO_REVIEW = 10
CONTEXT = 200


async def main() -> int:
    parser = argparse.ArgumentParser(description="Measure chunking on the sample.")
    parser.add_argument(
        "--review-dir",
        type=Path,
        required=True,
        help="where the report and the cuts go: outside the repository, new or empty",
    )
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args()

    try:
        check_review_dir(args.review_dir, REPO_ROOT)
    except ValueError as error:
        logger.error("Review directory refused: %s", error)
        return 2

    pool = await create_script_pool()
    try:
        repository = ArticleRepository(pool)
        targets = sorted(set(KNOWN_TARGETS.values()))
        corpus_ids = await repository.list_article_ids()
        drawn_ids, extra_ids = select_sample(corpus_ids, args.size, args.seed, targets)
        sample_ids = drawn_ids + extra_ids
        versions = await repository.fetch_versions(corpus_ids)
        unresolved = [arxiv_id for arxiv_id in sample_ids if versions.get(arxiv_id) is None]
        existing = await repository.fetch_snapshot_keys(sample_ids)
        missing = missing_units(sample_ids, versions, existing, ("html", "pdf"))
        if unresolved or missing:
            logger.error(
                "Not ready: articles without a version %d, units not stored %d. Run "
                "python -m scripts.fetch_fulltext --every-format until it completes, "
                "then this again.",
                len(unresolved),
                len(missing),
            )
            return 1

        model = create_embedding_model()
        records = {
            record["arxiv_id"]: record
            for record in await repository.list_articles(limit=len(corpus_ids))
        }

        started = time.perf_counter()
        sample = []
        for number, arxiv_id in enumerate(sample_ids, start=1):
            version = versions[arxiv_id]
            html = await repository.fetch_snapshot_content(arxiv_id, version, "html")
            pdf = await repository.fetch_snapshot_content(arxiv_id, version, "pdf")
            article = _measure(model, records[arxiv_id], version, html, pdf)
            sample.append(article)
            logger.info(
                "%d/%d %s: %s, %d chunks",
                number,
                len(sample_ids),
                arxiv_id,
                article.source or "failed",
                len(article.chunks),
            )
        seconds = time.perf_counter() - started
    finally:
        await pool.close()

    abstracts = [
        _measure(model, records[arxiv_id], versions[arxiv_id], None, None)
        for arxiv_id in corpus_ids
    ]
    drawn = sample[: len(drawn_ids)]

    over = over_window(_chunks(sample) + _chunks(abstracts), model.max_seq_length)
    uncovered = [article for article in sample + abstracts if article.covered is False]
    failed = [article for article in sample + abstracts if article.failure is not None]
    digest = run_digest(_chunks(sample))
    cuts = [cut for article in drawn for cut in article.cuts]
    between_sentences = [cut for cut in cuts if cut.place == "sentences"]
    review = random.Random(args.seed).sample(
        between_sentences, min(CUTS_TO_REVIEW, len(between_sentences))
    )

    report = [
        "Chunking measurement",
        f"Sample: {len(drawn_ids)} drawn with seed {args.seed}, and the known-item"
        f" targets {', '.join(targets)}.",
        f"Model: {model.model_name}, a window of {model.max_seq_length} tokens.",
        "Rules: docs/decisions/v5.0.md, written before this run.",
        "",
        "== The rules ==",
        "R-c1, R-c2 and R-c3 must be 0, and R-c4 the same in both runs.",
        f"R-c1 chunks over the window: {len(over)} of {len(_chunks(sample))} in the sample"
        f" and {len(_chunks(abstracts))} from every abstract",
        f"R-c2 articles whose chunks do not hold their text: {_ids(uncovered)}",
        f"R-c3 articles that failed: {_ids(failed)}",
        *[f"  {article.arxiv_id}: {article.failure}" for article in failed],
        f"R-c4 digest of the sample's chunks: {digest}",
        *_cut_lines(model, cuts, len(review)),
        "",
        f"== The {len(drawn)} drawn articles ==",
        *_drawn_lines(model, drawn),
        "",
        "== The known-item targets ==",
        *[_article_line(article) for article in sample if article.arxiv_id in targets],
        "",
        "== Scale ==",
        *_scale_lines(drawn, sample, abstracts),
        f"Time to read, extract and chunk the sample: {seconds:.0f} s",
    ]
    args.review_dir.mkdir(parents=True, exist_ok=True)
    _write(args.review_dir / "report.txt", report)
    _write(args.review_dir / "articles.txt", [_article_line(article) for article in sample])
    _write(args.review_dir / "cuts.md", _review_lines(model, cuts, review, args.seed))

    holds = not (over or uncovered or failed)
    logger.info("Report: %s", args.review_dir / "report.txt")
    logger.info("R-c1, R-c2 and R-c3: %s", "hold" if holds else "one does not hold, see the report")
    logger.info("R-c4 digest: %s", digest)
    return 0 if holds else 1


def _measure(
    model: EmbeddingModel, record: dict, version: int, html: bytes | None, pdf: bytes | None
) -> MeasuredArticle:
    return measure_article(
        arxiv_id=record["arxiv_id"],
        version=version,
        title=record["title"],
        abstract=record["summary"],
        html=html,
        pdf=pdf,
        count_tokens=model.count_tokens,
        max_tokens=model.max_seq_length,
    )


def _cut_lines(model: EmbeddingModel, cuts: list[Cut], reviewed: int) -> list[str]:
    places = Counter(cut.place for cut in cuts)
    formulas = [_tokens(model, cut.formula) for cut in cuts if cut.formula is not None]
    return [
        f"R-c5 cuts inside blocks of the drawn articles: {len(cuts)}; between "
        + ", ".join(f"{place} {places[place]}" for place in ("sentences", "rows", "words")),
        f"  inside a formula: {len(formulas)}; tokens of those formulas: {_spread(formulas)}",
        f"  to read by eye: {reviewed} between sentences, in cuts.md",
    ]


def _drawn_lines(model: EmbeddingModel, drawn: list[MeasuredArticle]) -> list[str]:
    sources = Counter(article.source or "failed" for article in drawn)
    lines = [
        "Chunks from: " + ", ".join(f"{source} {count}" for source, count in sources.most_common())
    ]
    for source in ("html", "pdf", "abstract"):
        own = [article for article in drawn if article.source == source]
        parts = [chunk for chunk in _chunks(own) if chunk.span is not None]
        lines += [
            f"{source}: {len(_chunks(own))} chunks, {len(parts)} of them parts of a cut block",
            f"  chunks per article: {_spread([len(article.chunks) for article in own])}",
            "  tokens per chunk, header included: "
            + _spread([chunk.tokens for chunk in _chunks(own)]),
            "  tokens of the text alone: "
            + _spread([_tokens(model, chunk.text) for chunk in _chunks(own)]),
        ]
    return lines


def _scale_lines(
    drawn: list[MeasuredArticle], sample: list[MeasuredArticle], abstracts: list[MeasuredArticle]
) -> list[str]:
    counts = [len(article.chunks) for article in drawn if article.failure is None]
    estimate, low, high = corpus_estimate(counts, len(abstracts))
    sample_ids = {article.arxiv_id for article in sample}
    rest = [article for article in abstracts if article.arxiv_id not in sample_ids]
    return [
        f"The whole corpus, {len(abstracts)} articles, with its text: about {estimate} chunks"
        f" (95% interval {low} to {high}), {statistics.fmean(counts):.1f} per drawn article",
        f"This sample with its text and the other {len(rest)} articles by their abstract:"
        f" {len(_chunks(sample)) + len(_chunks(rest))} chunks",
        f"Abstracts alone: {len(_chunks(abstracts))} chunks, more than one for"
        f" {sum(len(article.chunks) > 1 for article in abstracts)} articles",
    ]


def _article_line(article: MeasuredArticle) -> str:
    return (
        f"{article.arxiv_id}v{article.version} | {article.source or 'failed'}"
        f" | no text: {article.no_text_reason or '-'} | {article.blocks} blocks"
        f" | {len(article.chunks)} chunks | failure: {article.failure or '-'}"
    )


def _review_lines(
    model: EmbeddingModel, cuts: list[Cut], review: list[Cut], seed: int
) -> list[str]:
    lines = [
        "# Cuts to read",
        "",
        f"{len(review)} of the cuts between sentences, drawn with seed {seed}. Is each one the",
        "end of a sentence? If not, what is it: an abbreviation, a formula, a word, or else?",
    ]
    for number, cut in enumerate(review, start=1):
        lines += [
            "",
            f"## {number} | {_link(cut.before)}",
            "",
            f"...{cut.before.text[-CONTEXT:]}",
            "",
            "--- cut ---",
            "",
            f"{cut.after.text[:CONTEXT]}...",
        ]
    lines += ["", "# Cuts inside a formula", ""]
    lines += [
        f"- between {cut.place}, a formula of {_tokens(model, cut.formula)} tokens,"
        f" {_link(cut.before)}"
        for cut in cuts
        if cut.formula is not None
    ] or ["- none"]
    return lines


def _link(chunk: Chunk) -> str:
    return (
        f"https://arxiv.org/{chunk.source}/{chunk.arxiv_id}v{chunk.version}"
        f"#{chunk.anchors[0] if chunk.anchors else ''}"
    )


def _chunks(articles: list[MeasuredArticle]) -> list[Chunk]:
    return [chunk for article in articles for chunk in article.chunks]


def _tokens(model: EmbeddingModel, text: str) -> int:
    return model.count_tokens(text) - SPECIAL_TOKENS


def _ids(articles: list[MeasuredArticle]) -> str:
    return f"{len(articles)}" + "".join(f" {article.arxiv_id}" for article in articles)


def _spread(values: Sequence[int]) -> str:
    if not values:
        return "none"
    ordered = sorted(values)
    p10, p90 = (ordered[int(len(ordered) * share)] for share in (0.10, 0.90))
    return (
        f"min {ordered[0]}, p10 {p10}, median {statistics.median(ordered):.0f},"
        f" p90 {p90}, max {ordered[-1]}"
    )


def _write(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
