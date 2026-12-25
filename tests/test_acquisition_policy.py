"""The acquisition policy: sampling, missing units, answers and waits.

Pure functions, so every test is a call and a comparison: no database, no
network, no clock.
"""

import pytest

from indexing.acquisition_policy import (
    BASE_DELAY_SECONDS,
    FORMATS,
    MAX_ATTEMPTS,
    MAX_RETRY_AFTER_SECONDS,
    Action,
    Unit,
    decide_action,
    missing_units,
    retry_delay,
    select_sample,
)

# --- select_sample ---------------------------------------------------------

# A small corpus of 50 made-up ids, in sorted order.
POPULATION = [f"2608.{n:05d}" for n in range(1, 51)]

# Three ids inside POPULATION standing in for the known-item targets,
# and one id that is not in it.
TARGETS = ["2608.00007", "2608.00023", "2608.00041"]
NOT_IN_POPULATION = "9999.99999"

SEED = 7
OTHER_SEED = 8

# --- missing_units ---------------------------------------------------------

# Three sample articles, as a run sees them after resolving versions.
SAMPLE = ["2608.01247", "2607.21861", "2608.00912"]

# 2608.00912's version could not be resolved.
VERSIONS = {"2608.01247": 1, "2607.21861": 2, "2608.00912": None}

# Rows already stored: two of 2608.01247's v1 units, and one row of
# 2607.21861 that belongs to its older version, v1.
EXISTING = {
    ("2608.01247", 1, "html"),
    ("2608.01247", 1, "pdf"),
    ("2607.21861", 1, "html"),
}

# --- decide_action and retry_delay -----------------------------------------

# Numbers the world sets, such as status codes and the waits a server sends,
# are written as they are. Numbers this project chose come from the module,
# so a row keeps its meaning when one of them is retuned: a wait past the cap
# stays past the cap whatever the cap is.
PAST_THE_CAP = MAX_RETRY_AFTER_SECONDS + 1


def test_the_sample_does_not_depend_on_the_order_of_the_ids():
    """The ids come from a query; a resumed run must draw the same articles
    whatever order they arrive in."""
    in_order = select_sample(POPULATION, 10, SEED, TARGETS)
    reversed_order = select_sample(list(reversed(POPULATION)), 10, SEED, TARGETS)

    assert in_order == reversed_order


def test_the_seed_alone_decides_the_draw():
    """The same seed draws the same sample; another seed draws another, so the
    draw is random and not, say, the first ids in sorted order."""
    first = select_sample(POPULATION, 10, SEED, TARGETS)
    again = select_sample(POPULATION, 10, SEED, TARGETS)
    other = select_sample(POPULATION, 10, OTHER_SEED, TARGETS)

    assert first == again
    assert first != other


def test_a_larger_size_extends_the_sample():
    """Growing the sample keeps the articles already fetched."""
    small, _ = select_sample(POPULATION, 10, SEED, TARGETS)
    large, _ = select_sample(POPULATION, 20, SEED, TARGETS)

    assert large[: len(small)] == small


def test_every_target_is_in_the_sample_exactly_once():
    """A target the draw picks is not added again and one it leaves out is
    added, so no unit of a target is fetched twice. The targets are taken from
    the draw itself: with fixed ones, a seed could pick none of them and the
    test would pass without checking the first case."""
    drawn, _ = select_sample(POPULATION, 10, SEED, [])
    picked = drawn[0]
    left_out = next(arxiv_id for arxiv_id in POPULATION if arxiv_id not in drawn)

    random_ids, extra_ids = select_sample(POPULATION, 10, SEED, [picked, left_out])
    sample = random_ids + extra_ids

    assert picked in random_ids  # the case this test is for
    assert sample.count(picked) == 1
    assert sample.count(left_out) == 1


def test_a_required_id_outside_the_corpus_is_refused():
    """A target missing from the corpus means the target list is wrong; the
    error names it before any request is sent."""
    with pytest.raises(ValueError, match=NOT_IN_POPULATION):
        select_sample(POPULATION, 10, SEED, TARGETS + [NOT_IN_POPULATION])


def test_a_sample_as_large_as_the_corpus_is_drawn():
    """The limit is the corpus itself: a size equal to it is not beyond it."""
    random_ids, _ = select_sample(POPULATION, len(POPULATION), SEED, TARGETS)

    assert sorted(random_ids) == POPULATION


def test_a_size_beyond_the_corpus_is_refused():
    with pytest.raises(ValueError):
        select_sample(POPULATION, len(POPULATION) + 1, SEED, TARGETS)


def test_only_the_units_of_the_stored_version_not_yet_held_are_missing():
    """Each sample article exercises one rule: 2608.01247 has two of its
    three units stored; 2607.21861's stored row is of v1 while v2 is the one
    fixed, so it does not count; 2608.00912 has no version, so no unit. The
    order is the sample's, then the formats'."""
    assert missing_units(SAMPLE, VERSIONS, EXISTING, FORMATS) == [
        Unit("2608.01247", 1, "source"),
        Unit("2607.21861", 2, "html"),
        Unit("2607.21861", 2, "pdf"),
        Unit("2607.21861", 2, "source"),
    ]


def test_a_format_that_was_not_asked_for_is_not_missing():
    """2608.01247 has no source row, and nothing here wants one: only the PDF
    of 2607.21861 is missing."""
    assert missing_units(SAMPLE, VERSIONS, EXISTING, ("pdf",)) == [Unit("2607.21861", 2, "pdf")]


# Answers with and without a body. A body only decides a 200: the other
# statuses appear with both, so a body check placed before them, or one that
# forgets the status, turns some row wrong.
BODY = b"synthetic body"
EMPTY = b""


@pytest.mark.parametrize(
    ("status_code", "retry_after", "content", "expected"),
    [
        (200, None, BODY, Action.STORE_CONTENT),
        (200, PAST_THE_CAP, BODY, Action.STORE_CONTENT),
        (200, None, EMPTY, Action.RETRY),
        (200, PAST_THE_CAP, EMPTY, Action.STOP_RUN),
        (404, 0.0, BODY, Action.STORE_NOT_AVAILABLE),
        (404, 0.0, EMPTY, Action.STORE_NOT_AVAILABLE),
        (404, PAST_THE_CAP, BODY, Action.STORE_NOT_AVAILABLE),
        (403, None, BODY, Action.STOP_RUN),
        (403, None, EMPTY, Action.STOP_RUN),
        (None, None, None, Action.RETRY),
        (429, 30.0, BODY, Action.RETRY),
        (500, 30.0, BODY, Action.RETRY),
        (503, 30.0, BODY, Action.RETRY),
        (503, MAX_RETRY_AFTER_SECONDS, BODY, Action.RETRY),
        (504, PAST_THE_CAP, BODY, Action.STOP_RUN),
        (400, None, BODY, Action.SKIP_UNIT),
    ],
    ids=[
        "200-ok",
        "200-ignores-retry-after",
        "200-without-a-body-is-tried-again",
        "200-without-a-body-past-the-cap",
        "404-as-arxiv-sends-it",
        "404-without-a-body",
        "404-ignores-retry-after",
        "403-forbidden",
        "403-without-a-body",
        "no-response",
        "429-rate-limit",
        "500-server-error",
        "503-unavailable",
        "wait-at-the-cap",
        "wait-past-the-cap",
        "other-status",
    ],
)
def test_decide_action(status_code, retry_after, content, expected):
    assert decide_action(status_code, retry_after, content) is expected


@pytest.mark.parametrize(
    ("failed_attempts", "retry_after", "expected"),
    [
        (1, None, BASE_DELAY_SECONDS),
        (2, None, 2 * BASE_DELAY_SECONDS),
        (1, 150.0, 150.0),
        (MAX_ATTEMPTS, None, None),
        (MAX_ATTEMPTS, 150.0, None),
    ],
    ids=[
        "first-backoff",
        "backoff-doubles",
        "retry-after-as-sent",
        "attempts-spent",
        "attempts-spent-despite-retry-after",
    ],
)
def test_retry_delay(failed_attempts, retry_after, expected):
    assert retry_delay(failed_attempts, retry_after) == expected
