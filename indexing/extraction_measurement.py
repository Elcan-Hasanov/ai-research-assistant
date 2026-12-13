"""The rules of the text-extraction measurement, without I/O.

Three questions the measurement asks: what a word split at a line end of a
PDF is, judged by the same article's HTML (line_end_splits, html_word_forms,
split_kind); which hyphen rule the counts choose (hyphen_verdict); and which
pages the eye review reads, in what order (review_strata, review_order).
check_review_dir guards where the review files may go. The reads, the
extraction and the files happen in scripts/measure_text_extraction.py. The
rules were written before the measurement ran; docs/decisions/v5.0.md
records them with their dates.
"""

import random
import re
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Literal

# --- the review directory ---------------------------------------------------


def check_review_dir(review_dir: Path, repo_root: Path) -> None:
    """Refuse a review directory inside the repository or already in use.

    The review files hold arXiv's content and the text taken from it, which
    must not enter the repository, so the directory has to lie outside it.
    It has to be new or empty too, so one run's files are not mixed with
    another's. Raises ValueError saying which.
    """
    review_dir = review_dir.resolve()
    if review_dir.is_relative_to(repo_root.resolve()):
        raise ValueError(f"{review_dir} is inside the repository")
    if review_dir.exists() and (not review_dir.is_dir() or any(review_dir.iterdir())):
        raise ValueError(f"{review_dir} is not an empty directory")


# --- line-end hyphens -------------------------------------------------------

SplitKind = Literal["tex", "compound", "neutral", "unknown", "name", "other"]

# A word split at a line end: the fragment before the hyphen and the one
# after the line break. The second is only looked at, not taken, so in
# "a-\nb-\nc" it can also start the next split.
_SPLIT = re.compile(r"(\w+)-\n(?=(\w+))")
_WORD = re.compile(r"\w+")
_CHAIN = re.compile(r"\w+(?:-\w+)+")


def line_end_splits(pages: Sequence[str]) -> list[tuple[str, str]]:
    """Every word split at a line end, as the fragments before and after it.

    "computa-\\ntionally" gives ("computa", "tionally"), and "a-\\nb-\\nc"
    gives ("a", "b") and ("b", "c"). A hyphen after a space and a hyphen
    without a line break are not splits.
    """
    return [(match[1], match[2]) for page in pages for match in _SPLIT.finditer(page)]


def html_word_forms(text: str) -> tuple[set[str], set[str]]:
    """The words of an article's HTML text and its hyphenated pairs, lowercased.

    "A state-of-the-art model" gives the words a, state, of, the, art and
    model, and the pairs state-of, of-the and the-art, so a split anywhere in
    a hyphenated chain can be looked up.
    """
    text = text.lower()
    pairs = {
        f"{first}-{second}"
        for chain in _CHAIN.findall(text)
        for first, second in pairwise(chain.split("-"))
    }
    return set(_WORD.findall(text)), pairs


def split_kind(before: str, after: str, words: set[str], pairs: set[str]) -> SplitKind:
    """What a word split at a line end is, judged by the article's HTML text.

    A split between two lowercase letters is the case the hyphen rule
    decides: "tex" when the HTML has the joined word and not the hyphenated
    one, "compound" for the reverse, "neutral" when it has both and
    "unknown" when it has neither. An uppercase letter or a digit on either
    side makes it "name": every rule keeps that hyphen. Anything else, such
    as a letter without case, is "other".
    """
    last, first = before[-1], after[0]
    if last.islower() and first.islower():
        joined = (before + after).lower() in words
        hyphenated = f"{before}-{after}".lower() in pairs
        if joined and hyphenated:
            return "neutral"
        if joined:
            return "tex"
        if hyphenated:
            return "compound"
        return "unknown"
    if last.isupper() or first.isupper() or last.isdigit() or first.isdigit():
        return "name"
    return "other"


# Resamples for the interval of the TeX share. More would change the
# interval's last digits, not the verdict.
RESAMPLES = 2000


@dataclass(frozen=True)
class HyphenVerdict:
    """The hyphen rule the counts choose, with the counts and the interval behind it.

    interval is the 95% interval of the TeX share among TeX and compound
    splits, None when no article has either.
    """

    rule: Literal["A", "B"]
    tex: int
    compound: int
    unknown: int
    interval: tuple[float, float] | None


def hyphen_verdict(
    counts: Sequence[tuple[int, int, int]], rng: random.Random, resamples: int = RESAMPLES
) -> HyphenVerdict:
    """Rule A or B from each article's (tex, compound, unknown) split counts.

    A needs two things: more TeX splits than compound and unknown splits
    together, and a 95% interval of the TeX share that lies wholly above one
    half. Otherwise B stays. The interval resamples articles, not splits:
    one article's splits share its author and its words, so they are not
    independent, and one long article could otherwise decide alone.
    Articles without a TeX or a compound split carry no share and are left
    out of the resampling.
    """
    tex = sum(t for t, _, _ in counts)
    compound = sum(c for _, c, _ in counts)
    unknown = sum(u for _, _, u in counts)
    informative = [(t, c) for t, c, _ in counts if t + c]
    if not informative:
        return HyphenVerdict("B", tex, compound, unknown, None)
    shares = []
    for _ in range(resamples):
        drawn = rng.choices(informative, k=len(informative))
        shares.append(sum(t for t, _ in drawn) / sum(t + c for t, c in drawn))
    cuts = statistics.quantiles(shares, n=40)  # a cut point every 2.5%
    interval = (cuts[0], cuts[-1])
    rule = "A" if tex > compound + unknown and interval[0] > 0.5 else "B"
    return HyphenVerdict(rule, tex, compound, unknown, interval)


# --- the eye review ---------------------------------------------------------

STRATA = ("html-no-errors", "html-few-errors", "html-many-errors", "pdf")

# The review reads at least 8 pages and stops once 4 pages in a row show no
# new class of error, at 15 pages at most. The script writes the files of
# the first 15 in review order.
REVIEW_AT_MOST = 15


def review_strata(
    pages: Mapping[str, tuple[str, float | None]],
) -> tuple[dict[str, list[str]], float | None]:
    """Each page's stratum for the eye review, and the error-share cut.

    pages maps an article id to the source its text came from, "html" or
    "pdf", and its HTML error share. A page from the PDF is "pdf", whatever
    its HTML's share. A page from the HTML is "html-no-errors" without error
    blocks, else "html-few-errors" up to the cut and "html-many-errors"
    above it. The cut is the median error share of the pages from the HTML
    that have errors; None when none does.
    """
    with_errors = [share for source, share in pages.values() if source == "html" and share]
    cut = statistics.median(with_errors) if with_errors else None
    strata: dict[str, list[str]] = {name: [] for name in STRATA}
    for arxiv_id, (source, share) in pages.items():
        if source == "pdf":
            name = "pdf"
        elif not share:
            name = "html-no-errors"
        elif share <= cut:
            name = "html-few-errors"
        else:
            name = "html-many-errors"
        strata[name].append(arxiv_id)
    return strata, cut


def review_order(
    strata: Mapping[str, Sequence[str]], rng: random.Random, limit: int = REVIEW_AT_MOST
) -> list[tuple[str, str]]:
    """The pages to review as (stratum, article id), at most limit of them.

    Each stratum is shuffled, then one page is taken from each in turn, so
    the first pages already cover every stratum that has one. A stratum
    that runs out is skipped. The ids are sorted before the shuffle, so the
    order depends on the seed alone.
    """
    queues = []
    for name in STRATA:
        ids = sorted(strata.get(name, ()))
        rng.shuffle(ids)
        queues.append((name, ids))
    order = []
    for turn in range(max(len(ids) for _, ids in queues)):
        order += [(name, ids[turn]) for name, ids in queues if turn < len(ids)]
    return order[:limit]
