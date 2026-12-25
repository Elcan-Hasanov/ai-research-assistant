"""Measure text extraction on the full-text sample and write the eye-review files.

From the repo root, once scripts.fetch_fulltext --every-format has stored the
sample:
    python -m scripts.measure_text_extraction --review-dir ../v5.3-review

Every article of the sample gets its text from extract_article_text, as the
pipeline will. The report counts where the text came from and why, the
signals of R1, R2 and the acceptance criteria, and the line-end hyphens that
choose between rules A and B; the rules were written before the run, in
docs/decisions/v5.0.md. The drawn articles and the known-item targets are
reported apart, since rates come from the drawn ones alone.

The report and the review files go to --review-dir and nowhere else: they
hold arXiv's content, which must not enter the repository, so the directory
has to lie outside it. Nothing is written to the database.
"""

import argparse
import asyncio
import logging
import random
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from bs4 import BeautifulSoup

from app.core.database import create_script_pool
from app.repositories.article_repository import ArticleRepository
from indexing.acquisition_policy import missing_units, select_sample
from indexing.article_text import (
    ABSTRACT_NOT_FOUND,
    ERRORS_ABOVE,
    FOUND_BELOW,
    TOO_MANY_ERRORS,
    ArticleText,
    extract_article_text,
)
from indexing.extraction_measurement import (
    REVIEW_AT_MOST,
    HyphenVerdict,
    check_review_dir,
    html_word_forms,
    hyphen_verdict,
    line_end_splits,
    review_order,
    review_strata,
    split_kind,
)
from indexing.hidden_text import HIDDEN_BELOW, RECORDED_BELOW
from indexing.pdf_text import pdf_page_lines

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

# R2, written before the run for a draw of 100: this many pages rejected by
# R1 reopen the choice of the HTML as the primary source.
REOPEN_AT = 10

# A word split at a line end by a hyphen character other than "-". Neither
# hyphen rule sees it, so the report counts it apart.
_OTHER_HYPHEN_SPLIT = re.compile(r"\w[­‐‑]\n(?=\w)")

# Examples the report shows for each kind of split.
EXAMPLES = 8


@dataclass
class Article:
    """What the run keeps of one article version: its text and the signals taken from it.

    splits holds (kind, before, after) for each line-end split of the PDF and
    is None outside the hyphen measurement: only an article whose text comes
    from the HTML and that has a PDF can judge its splits.
    """

    arxiv_id: str
    version: int
    text: ArticleText | None = None
    failures: list[str] = field(default_factory=list)
    anchors: int = 0
    missing_anchors: list[str] = field(default_factory=list)
    math_without_alttext: int = 0
    color_variables: bool = False
    splits: list[tuple[str, str, str]] | None = None
    other_hyphen_splits: int = 0


async def measure(repository: ArticleRepository, arxiv_id: str, version: int) -> Article:
    """Extract one article version's text and take the signals the report counts."""
    article = Article(arxiv_id, version)
    abstract = (await repository.get_by_arxiv_id(arxiv_id))["summary"]
    html = await repository.fetch_snapshot_content(arxiv_id, version, "html")
    pdf = await repository.fetch_snapshot_content(arxiv_id, version, "pdf")

    ids: set[str] = set()
    if html is not None:
        page = BeautifulSoup(html, "lxml")
        ids = {tag["id"] for tag in page.find_all(id=True)}
        article.math_without_alttext = sum(
            not math.has_attr("alttext") for math in page.find_all("math")
        )
        article.color_variables = b"--ltx-fg-color" in html or b"--ltx-bg-color" in html

    # An error in one article is recorded with its type and message, and the
    # run goes on to the next: the report lists it instead of the run ending.
    try:
        article.text = extract_article_text(html, pdf, abstract)
    except Exception as error:
        article.failures.append(f"extraction: {type(error).__name__}: {error}")
        return article

    text = article.text
    if text.source != "html":
        return article
    anchors = [block.anchor for block in text.extraction.blocks if block.anchor]
    article.anchors = len(anchors)
    article.missing_anchors = [anchor for anchor in anchors if anchor not in ids]
    if pdf is None:
        return article
    try:
        pages = pdf_page_lines(pdf)
    except Exception as error:
        article.failures.append(f"page lines: {type(error).__name__}: {error}")
        return article
    words, pairs = html_word_forms(" ".join(block.text for block in text.extraction.blocks))
    article.splits = [
        (split_kind(before, after, words, pairs), before, after)
        for before, after in line_end_splits(pages)
    ]
    article.other_hyphen_splits = sum(len(_OTHER_HYPHEN_SPLIT.findall(page)) for page in pages)
    return article


async def main() -> int:
    parser = argparse.ArgumentParser(description="Measure text extraction on the sample.")
    parser.add_argument(
        "--review-dir",
        type=Path,
        required=True,
        help="where the report and the review files go: outside the repository, new or empty",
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
        random_ids, extra_ids = select_sample(
            await repository.list_article_ids(), args.size, args.seed, targets
        )
        sample_ids = random_ids + extra_ids
        versions = await repository.fetch_versions(sample_ids)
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

        articles: dict[str, Article] = {}
        for number, arxiv_id in enumerate(sample_ids, start=1):
            article = await measure(repository, arxiv_id, versions[arxiv_id])
            articles[arxiv_id] = article
            outcome = (article.text.source or "no text") if article.text else "failed"
            logger.info("%d/%d %s: %s", number, len(sample_ids), arxiv_id, outcome)

        drawn = [articles[arxiv_id] for arxiv_id in random_ids]
        judged = [article for article in drawn if article.splits is not None]
        verdict = hyphen_verdict(
            [_split_counts(article) for article in judged], random.Random(args.seed)
        )
        strata, cut = review_strata(
            {
                article.arxiv_id: (article.text.source, article.text.error_share)
                for article in drawn
                if article.text is not None and article.text.source is not None
            }
        )
        order = review_order(strata, random.Random(args.seed))

        args.review_dir.mkdir(parents=True, exist_ok=True)
        files = []
        for number, (stratum, arxiv_id) in enumerate(order, start=1):
            files.append(
                await _write_review_files(
                    repository, args.review_dir, number, stratum, articles[arxiv_id]
                )
            )
    finally:
        await pool.close()

    report = [
        "Text extraction measurement",
        f"Sample: {len(random_ids)} drawn with seed {args.seed}, and the known-item"
        f" targets {', '.join(targets)}.",
        "Rules: docs/decisions/v5.0.md, written before this run.",
        "",
        f"== The {len(random_ids)} drawn articles ==",
        *_drawn_lines(drawn, args.size),
        "",
        "== Line-end hyphens: rule A or B ==",
        *_hyphen_lines(judged, verdict),
        "",
        "== The known-item targets ==",
        *[_target_line(articles[arxiv_id]) for arxiv_id in targets],
        "",
        "== Eye review ==",
        "Strata of the drawn pages with text: "
        + ", ".join(f"{name} {len(ids)}" for name, ids in strata.items()),
        f"Error-share cut between few and many: {_number(cut)}"
        " (the median error share of the HTML pages with errors)",
        f"Files written for {len(order)} pages; the order is in review_order.md.",
        "Every hidden and small piece of the drawn articles: hidden_and_small.md.",
    ]
    (args.review_dir / "report.txt").write_text("\n".join(report) + "\n", encoding="utf-8")
    (args.review_dir / "review_order.md").write_text(
        "\n".join(_order_lines(order, articles, files)) + "\n", encoding="utf-8"
    )
    (args.review_dir / "hidden_and_small.md").write_text(
        "\n".join(_hidden_and_small_lines(drawn)) + "\n", encoding="utf-8"
    )

    rejected = sum(_rejected_by_r1(article.text) for article in drawn if article.text)
    failures = sum(len(article.failures) for article in articles.values())
    logger.info("Report: %s", args.review_dir / "report.txt")
    logger.info(
        "R1 rejected %d of the drawn HTML pages; R2 %s",
        rejected,
        "reopens the primary source" if rejected >= REOPEN_AT else "keeps the HTML",
    )
    logger.info("Hyphen rule: %s", verdict.rule)
    logger.info(
        "Failures: %d. Review files: %d pages in %s", failures, len(order), args.review_dir
    )
    return 0


async def _write_review_files(
    repository: ArticleRepository, review_dir: Path, number: int, stratum: str, article: Article
) -> str:
    """Write a page's extraction and a copy of its stored source; return the extraction's file."""
    text = article.text
    stem = f"{number:02d}_{article.arxiv_id}v{article.version}"
    source_name = f"{stem}.{text.source}"
    content = await repository.fetch_snapshot_content(
        article.arxiv_id, article.version, text.source
    )
    (review_dir / source_name).write_bytes(content)
    review_name = f"{stem}_{stratum}.md"
    lines = _review_lines(number, stratum, article, source_name)
    (review_dir / review_name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return review_name


def _review_lines(number: int, stratum: str, article: Article, source_name: str) -> list[str]:
    text = article.text
    extraction = text.extraction
    errors = set(extraction.error_blocks)
    lines = [
        f"# {number:02d} | {article.arxiv_id}v{article.version} | {stratum}",
        "",
        f"- Text from: {text.source}; stored copy: {source_name}",
        f"- On arXiv: https://arxiv.org/{text.source}/{article.arxiv_id}v{article.version}",
        f"- Why the HTML was not used: {', '.join(text.html_rejected) or '-'}",
        f"- Error share: {_number(text.error_share)};"
        f" abstract found: {_number(text.abstract_found)}",
        f"- Blocks: {len(extraction.blocks)}, with a conversion error: {len(errors)}",
        "",
        "## Blocks",
    ]
    for block in extraction.blocks:
        place = " > ".join(block.section_path) or "no section"
        anchor = f"#{block.anchor}" if block.anchor else "top of the page"
        error = " | ERROR" if block.order in errors else ""
        lines += [
            "",
            f"### {block.order} | {block.kind} | {place} | {anchor}{error}",
            "",
            block.text,
        ]
    lines += ["", "## Hidden text", ""]
    lines += [
        f"- {record.anchor or 'top'} | {', '.join(record.reasons)} | {record.text}"
        for record in extraction.hidden
    ] or ["- none"]
    lines += ["", "## Small text kept", ""]
    lines += [
        f"- {record.anchor or 'top'} | {record.size} | {record.text}"
        for record in extraction.small
    ] or ["- none"]
    lines += ["", "## Text no block took, in characters", ""]
    lines += [f"- {container}: {count}" for container, count in extraction.unplaced] or ["- none"]
    return lines


def _order_lines(
    order: list[tuple[str, str]], articles: dict[str, Article], files: list[str]
) -> list[str]:
    lines = [
        "# Review order",
        "",
        "Read in this order: at least 8 pages, stopping once 4 pages in a row show no",
        f"new class of error, and {REVIEW_AT_MOST} at most.",
        "",
        "| # | Article | Stratum | Text from | Error share | File |",
        "|---|---|---|---|---|---|",
    ]
    for number, ((stratum, arxiv_id), name) in enumerate(zip(order, files, strict=True), start=1):
        article = articles[arxiv_id]
        lines.append(
            f"| {number:02d} | {arxiv_id}v{article.version} | {stratum} | {article.text.source}"
            f" | {_number(article.text.error_share)} | {name} |"
        )
    return lines


def _hidden_and_small_lines(drawn: list[Article]) -> list[str]:
    lines = [
        "# Hidden and small text of the drawn articles",
        "",
        "Every piece left out as hidden, with its reasons, and every piece kept below",
        f"{RECORDED_BELOW} of the body size, with its size. A legitimate piece among the",
        f"hidden ones for size (below {HIDDEN_BELOW}) reopens that threshold.",
    ]
    for article in drawn:
        if article.text is None or article.text.extraction is None:
            continue
        extraction = article.text.extraction
        if not extraction.hidden and not extraction.small:
            continue
        lines += ["", f"## {article.arxiv_id}v{article.version}, text from {article.text.source}"]
        lines += [
            f"- hidden | {record.anchor or 'top'} | {', '.join(record.reasons)} | {record.text}"
            for record in extraction.hidden
        ]
        lines += [
            f"- small | {record.anchor or 'top'} | {record.size} | {record.text}"
            for record in extraction.small
        ]
    return lines


def _drawn_lines(drawn: list[Article], size: int) -> list[str]:
    texts = [article.text for article in drawn if article.text is not None]
    from_html = [article for article in drawn if article.text and article.text.source == "html"]
    rejected = [text for text in texts if _rejected_by_r1(text)]
    both = sum(set(_R1_REASONS) <= set(text.html_rejected) for text in rejected)
    lines = [
        "Text source: " + _counts(Counter(text.source or "none" for text in texts)),
        "Why the HTML was not used: "
        + _counts(Counter(reason for text in texts for reason in text.html_rejected)),
        "Why there is no text: "
        + _counts(Counter(text.no_text_reason for text in texts if text.no_text_reason)),
        f"R1 (errors above {ERRORS_ABOVE}, abstract found below {FOUND_BELOW}):"
        f" rejected {len(rejected)}, of them for both reasons {both}",
        f"R2 ({REOPEN_AT} or more rejected reopen the HTML as the primary source): "
        + ("reopen" if len(rejected) >= REOPEN_AT else "the HTML stays"),
    ]
    if size != 100:
        lines.append(f"  R2 was written for 100 drawn articles; this run drew {size}.")

    with_blocks = sum(text.error_share is not None for text in texts)
    with_errors = sorted(
        (article.text.error_share, article.arxiv_id)
        for article in drawn
        if article.text and article.text.error_share
    )
    found = sorted(
        (article.text.abstract_found, article.arxiv_id)
        for article in drawn
        if article.text and article.text.abstract_found is not None
    )
    lines += [
        f"Error share on {with_blocks} HTML pages with blocks: none on"
        f" {with_blocks - len(with_errors)}; on the other {len(with_errors)}:"
        f" {_spread([share for share, _ in with_errors])}",
        "  highest: " + _by_article(reversed(with_errors[-5:])),
        f"Abstract found on {len(found)} pages: {_spread([share for share, _ in found])};"
        f" below {FOUND_BELOW} on {sum(share < FOUND_BELOW for share, _ in found)}",
        "  lowest: " + _by_article(found[:5]),
    ]
    for source in ("html", "pdf"):
        lengths = [_characters(text) for text in texts if text.source == source]
        lines.append(f"Characters of text from the {source}: {_spread(lengths, digits=0)}")

    anchors = sum(article.anchors for article in from_html)
    missing = [
        f"{article.arxiv_id}#{anchor}"
        for article in from_html
        for anchor in article.missing_anchors
    ]
    lines += [
        f"AC2 anchors of text from the HTML found on their page: {anchors - len(missing)}"
        f" of {anchors}; missing: {', '.join(missing[:5]) or 'none'}",
        "  (an anchor of text from the PDF is a page number taken from the page count)",
        "AC4 formulas without alttext: "
        f"{sum(article.math_without_alttext for article in drawn)} on"
        f" {sum(article.math_without_alttext > 0 for article in drawn)} pages",
    ]
    for source in ("html", "pdf"):
        own = [text.extraction for text in texts if text.source == source]
        hidden = [record for extraction in own for record in extraction.hidden]
        small = [record for extraction in own for record in extraction.small]
        reasons = Counter(reason for record in hidden for reason in record.reasons)
        lines += [
            f"AC6 hidden text from the {source}: {len(hidden)} records on"
            f" {sum(bool(extraction.hidden) for extraction in own)} pages;"
            f" reasons: {_counts(reasons)}",
            f"  small text kept from the {source}: {len(small)} records on"
            f" {sum(bool(extraction.small) for extraction in own)} pages",
        ]

    unplaced = Counter()
    for article in from_html:
        unplaced.update(dict(article.text.extraction.unplaced))
    failures = [
        f"{article.arxiv_id} {failure}" for article in drawn for failure in article.failures
    ]
    lines += [
        "Text no block took, in characters: " + _counts(unplaced),
        "Pages with LaTeXML's colour variables (--ltx-fg-color, --ltx-bg-color): "
        + str(sum(article.color_variables for article in drawn)),
        "Failures: " + ("; ".join(failures) or "none"),
    ]
    return lines


def _hyphen_lines(judged: list[Article], verdict: HyphenVerdict) -> list[str]:
    splits = [split for article in judged for split in article.splits]
    kinds = Counter(kind for kind, _, _ in splits)
    examples = {kind: [] for kind in ("tex", "compound", "neutral", "unknown", "name", "other")}
    for kind, before, after in splits:
        if len(examples[kind]) < EXAMPLES:
            examples[kind].append(f"{before}|{after}")
    if verdict.interval is None:
        share = "no TeX or compound split"
    else:
        low, high = verdict.interval
        share = (
            f"{_number(verdict.tex / (verdict.tex + verdict.compound))};"
            f" 95% interval {_number(low)} to {_number(high)}, from resampled articles"
        )
    ahead = verdict.tex > verdict.compound + verdict.unknown
    above = verdict.interval is not None and verdict.interval[0] > 0.5
    return [
        f"Drawn articles with their text from the HTML and a PDF: {len(judged)};"
        f" line-end splits: {len(splits)}",
        "Lowercase on both sides: "
        + ", ".join(f"{kind} {kinds[kind]}" for kind in ("tex", "compound", "neutral", "unknown")),
        f"Kept by every rule: name {kinds['name']}, other {kinds['other']}",
        "Splits with another hyphen character (U+00AD, U+2010, U+2011): "
        + str(sum(article.other_hyphen_splits for article in judged)),
        f"TeX share among TeX and compound splits: {share}",
        f"A needs TeX above compound + unknown ({verdict.tex} >"
        f" {verdict.compound + verdict.unknown}: {_yes(ahead)}) and the interval wholly"
        f" above 0.5 ({_yes(above)})",
        f"Verdict: rule {verdict.rule}",
        "Examples, before|after:",
        *[f"  {kind}: {', '.join(found) or '-'}" for kind, found in examples.items()],
    ]


def _target_line(article: Article) -> str:
    head = f"{article.arxiv_id}v{article.version}: "
    if article.text is None:
        return head + "; ".join(article.failures)
    text = article.text
    parts = [
        f"text from {text.source or 'nowhere'}",
        f"HTML not used: {', '.join(text.html_rejected) or '-'}",
        f"no text: {text.no_text_reason or '-'}",
        f"error share {_number(text.error_share)}",
        f"abstract found {_number(text.abstract_found)}",
    ]
    if text.extraction is not None:
        parts += [
            f"{len(text.extraction.blocks)} blocks, {_characters(text)} characters",
            f"hidden {len(text.extraction.hidden)}, small {len(text.extraction.small)}",
        ]
    if text.source == "html":
        found = article.anchors - len(article.missing_anchors)
        parts.append(f"anchors found {found} of {article.anchors}")
    if article.failures:
        parts.append("failures: " + "; ".join(article.failures))
    return head + "; ".join(parts)


_R1_REASONS = (TOO_MANY_ERRORS, ABSTRACT_NOT_FOUND)


def _rejected_by_r1(text: ArticleText) -> bool:
    return any(reason in _R1_REASONS for reason in text.html_rejected)


def _split_counts(article: Article) -> tuple[int, int, int]:
    kinds = Counter(kind for kind, _, _ in article.splits)
    return kinds["tex"], kinds["compound"], kinds["unknown"]


def _characters(text: ArticleText) -> int:
    return sum(len(block.text) for block in text.extraction.blocks)


def _number(value: float | None, digits: int = 3) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _spread(values: list[float], digits: int = 3) -> str:
    if not values:
        return "none"
    return (
        f"min {_number(min(values), digits)}, median {_number(statistics.median(values), digits)},"
        f" max {_number(max(values), digits)}"
    )


def _by_article(values) -> str:
    return ", ".join(f"{arxiv_id} {_number(value)}" for value, arxiv_id in values) or "none"


def _counts(counter: Counter) -> str:
    return ", ".join(f"{key} {count}" for key, count in counter.most_common()) or "none"


def _yes(value: bool) -> str:
    return "yes" if value else "no"


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
