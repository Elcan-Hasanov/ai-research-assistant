"""The rules of the chunking measurement, without I/O.

measure_article extracts and chunks one article version, as the pipeline
will, and keeps what the rules ask about it. R-c1 to R-c5 were written
before the measurement ran; docs/decisions/v5.0.md records them. The reads,
the report and the files happen in scripts/measure_chunking.py.
"""

import hashlib
import math
import re
import statistics
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

from indexing.article_text import extract_article_text
from indexing.chunking import INCLUDED_KINDS, ROW_KINDS, Chunk, chunk_article
from indexing.extracted_text import Block, normalize_text

# A "$" that opens or closes a formula: the backslashes before it come in
# pairs. After an odd number of them it is a dollar sign, as TeX reads it.
_FORMULA_MARK = re.compile(r"(?<!\\)(?:\\\\)*\$")


@dataclass(frozen=True)
class Cut:
    """One place where a block was cut, with the chunks on its two sides.

    place is what the cut stands between. formula is the formula the cut
    lies inside, with its dollar signs, or None.
    """

    before: Chunk
    after: Chunk
    place: Literal["sentences", "rows", "words"]
    formula: str | None


@dataclass(frozen=True)
class MeasuredArticle:
    """What a run keeps of one article version.

    source is where the chunks came from: "html", "pdf" or "abstract", and
    None when the article failed. no_text_reason says why there was no text
    to chunk, failure what went wrong. covered answers R-c2 and is None for
    a failed article, which has no chunks to ask about.
    """

    arxiv_id: str
    version: int
    source: str | None
    no_text_reason: str | None = None
    failure: str | None = None
    blocks: int = 0
    chunks: tuple[Chunk, ...] = ()
    covered: bool | None = None
    cuts: tuple[Cut, ...] = ()


def measure_article(
    *,
    arxiv_id: str,
    version: int,
    title: str,
    abstract: str,
    html: bytes | None,
    pdf: bytes | None,
    count_tokens: Callable[[str], int],
    max_tokens: int,
) -> MeasuredArticle:
    """Extract and chunk one article version, and take what the rules ask for.

    An unexpected error is recorded with its type and message instead of
    raised, so one article does not end the run and the report lists it.
    """
    try:
        text = extract_article_text(html, pdf, abstract)
        blocks = text.extraction.blocks if text.extraction is not None else ()
        chunks = chunk_article(
            arxiv_id=arxiv_id,
            version=version,
            title=title,
            abstract=abstract,
            source=text.source,
            blocks=blocks,
            count_tokens=count_tokens,
            max_tokens=max_tokens,
        )
    except Exception as error:
        return MeasuredArticle(arxiv_id, version, None, failure=f"{type(error).__name__}: {error}")

    if text.source is None:
        expected = [normalize_text(abstract)]
    else:
        expected = [block.text for block in blocks if block.kind in INCLUDED_KINDS]
    return MeasuredArticle(
        arxiv_id,
        version,
        text.source or "abstract",
        no_text_reason=text.no_text_reason,
        blocks=len(blocks),
        chunks=tuple(chunks),
        covered=holds_text(chunks, expected),
        cuts=tuple(find_cuts(chunks, blocks)),
    )


def over_window(chunks: Iterable[Chunk], max_tokens: int) -> list[Chunk]:
    """R-c1: the chunks whose embedding text the model would cut."""
    return [chunk for chunk in chunks if chunk.tokens > max_tokens]


def holds_text(chunks: Iterable[Chunk], texts: Iterable[str]) -> bool:
    """R-c2: whether the chunks hold the texts once each, in order, and nothing else."""
    return " ".join(chunk.text for chunk in chunks) == " ".join(texts)


def run_digest(chunks: Iterable[Chunk]) -> str:
    """R-c4: one SHA-256 over every field of every chunk, in order.

    The content hash alone would miss a run that gives the same texts with
    other positions, such as the anchors in another order.
    """
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(repr(chunk).encode("utf-8"))
    return digest.hexdigest()


def find_cuts(chunks: Sequence[Chunk], blocks: Iterable[Block]) -> list[Cut]:
    """R-c5: every place where a block was cut, in reading order.

    A part that starts past its block's beginning continues the block the
    chunk before it belongs to, so a cut lies between the two. Cuts of an
    API abstract, which has no block, are left out.
    """
    by_order = {block.order: block for block in blocks}
    cuts = []
    for before, after in pairwise(chunks):
        if after.span is None or after.span[0] == 0 or after.first_block is None:
            continue
        block = by_order[after.first_block]
        if block.kind in ROW_KINDS and before.text.endswith(" ;"):
            place = "rows"
        elif block.kind not in ROW_KINDS and before.text[-1] in ".?!" and after.text[0].isupper():
            place = "sentences"
        else:
            place = "words"
        formula = formula_at(block.text, before.span[1]) if after.source == "html" else None
        cuts.append(Cut(before, after, place, formula))
    return cuts


def formula_at(text: str, position: int) -> str | None:
    """The formula a position lies inside, with its dollar signs; None outside one."""
    marks = [match.end() - 1 for match in _FORMULA_MARK.finditer(text)]
    for opening, closing in zip(marks[::2], marks[1::2], strict=False):
        if opening < position < closing:
            return text[opening : closing + 1]
    return None


def corpus_estimate(per_article: Sequence[int], articles: int) -> tuple[int, int, int]:
    """The chunks of a corpus from the drawn articles' counts: estimate, low, high.

    low and high are the 95% interval of the drawn articles' mean, 1.96
    standard errors to each side, times the number of articles.
    """
    mean = statistics.fmean(per_article)
    margin = 1.96 * statistics.stdev(per_article) / math.sqrt(len(per_article))
    low, high = mean - margin, mean + margin
    return round(articles * mean), round(articles * low), round(articles * high)
