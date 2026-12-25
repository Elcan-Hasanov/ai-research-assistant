"""The rules of full-text acquisition, without I/O.

Four questions a run asks: which articles (select_sample), which of their
units are still missing (missing_units), what an answer from arXiv means
(decide_action), and how long to wait before trying a unit again
(retry_delay). Each takes plain values and returns one; the waiting, the
requests and the writes happen in acquisition_fetcher.py.
"""

import random
from collections.abc import Collection, Mapping, Sequence
from enum import Enum, auto
from typing import NamedTuple

# The formats arXiv serves for a version: HTML, PDF and the e-print source.
# A run that wants every format requests them in this order.
FORMATS = ("html", "pdf", "source")

# Attempts per unit, and the first wait, doubled after each failure. Borrowed,
# not measured: a unit left behind is tried again by the next run.
MAX_ATTEMPTS = 3
BASE_DELAY_SECONDS = 3.0

# A host that asks for a longer wait than this is overloaded for longer than
# a run should sit idle; the run stops and is resumed later.
MAX_RETRY_AFTER_SECONDS = 300.0


class Unit(NamedTuple):
    """One request and one stored row: a format of a version of an article."""

    arxiv_id: str
    version: int
    format: str


class Action(Enum):
    """What the fetcher does with an answer from arXiv.

    Compared by identity (`action is Action.RETRY`). The members carry no
    meaningful value and are never stored.
    """

    STORE_CONTENT = auto()
    STORE_NOT_AVAILABLE = auto()
    RETRY = auto()
    STOP_RUN = auto()
    SKIP_UNIT = auto()


def select_sample(
    article_ids: Sequence[str],
    size: int,
    seed: int,
    required_ids: Sequence[str],
) -> tuple[list[str], list[str]]:
    """Draw a reproducible random sample of articles, plus the required ones.

    Returns (random_ids, extra_ids). random_ids are `size` ids drawn with
    `seed`. They depend only on which ids are given, not on their order, and a
    larger size extends a smaller one: its first n ids are the size-n sample.
    extra_ids are the required ids the draw did not pick, sorted. They were
    picked by hand, so rates are computed on random_ids alone.
    """
    population = sorted(article_ids)

    missing = sorted(set(required_ids) - set(population))
    if missing:
        raise ValueError(f"required ids are not among the articles: {missing}")
    if size > len(population):
        raise ValueError(f"sample size {size} exceeds the {len(population)} articles")

    # Shuffle the whole population once, then cut it. The shuffled order does
    # not depend on size, so a larger size only adds ids at the end.
    # rng.sample(population, size) does not promise that.
    random.Random(seed).shuffle(population)
    random_ids = population[:size]

    drawn = set(random_ids)
    extra_ids = sorted(arxiv_id for arxiv_id in required_ids if arxiv_id not in drawn)
    return random_ids, extra_ids


def missing_units(
    sample_ids: Sequence[str],
    versions: Mapping[str, int | None],
    existing: Collection[tuple[str, int, str]],
    formats: Sequence[str],
) -> list[Unit]:
    """The units in formats no stored row holds yet, in sample order, then format order.

    versions is each article's stored version, the one a run is fixed to. An
    article whose version is unknown gets no unit: nothing is requested
    without a version. A row of another version does not count. formats has no
    default: an article does not need every format, and which ones it needs is
    for the caller to say.
    """
    units: list[Unit] = []
    for arxiv_id in sample_ids:
        version = versions.get(arxiv_id)
        if version is None:
            continue
        for fmt in formats:
            if (arxiv_id, version, fmt) not in existing:
                units.append(Unit(arxiv_id=arxiv_id, version=version, format=fmt))
    return units


def decide_action(
    status_code: int | None, retry_after: float | None, content: bytes | None
) -> Action:
    """What to do with one answer. status_code and content are None when no
    response came.

    The status is read before Retry-After: arXiv sends Retry-After: 0 with
    its 404, and a 404 is an answer, not a failure to retry. A 200 without a
    body is no answer either, and a stored row is never asked for again, so
    it is tried again like a failed request, under the same cap. content has
    no default: any default is a guess about the body, and a wrong guess
    either stores empty bodies as content or stores nothing at all.
    """
    if status_code == 200 and content:
        return Action.STORE_CONTENT
    if status_code == 404:
        return Action.STORE_NOT_AVAILABLE
    if status_code == 403:
        return Action.STOP_RUN
    # A 200 that reaches this point has an empty body.
    if status_code in (None, 200, 429) or 500 <= status_code < 600:
        if retry_after is not None and retry_after > MAX_RETRY_AFTER_SECONDS:
            return Action.STOP_RUN
        return Action.RETRY
    return Action.SKIP_UNIT


def retry_delay(failed_attempts: int, retry_after: float | None) -> float | None:
    """Seconds to wait before the unit's next attempt, or None to give it up.

    failed_attempts counts this unit's failures so far, from 1. retry_after
    has no default: a caller that forgot it would wait the backoff instead of
    what the host asked for, and nothing would show it.
    """
    if failed_attempts >= MAX_ATTEMPTS:
        return None
    if retry_after is not None:
        return retry_after
    return BASE_DELAY_SECONDS * 2 ** (failed_attempts - 1)
