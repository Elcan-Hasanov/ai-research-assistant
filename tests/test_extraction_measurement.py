"""The rules of the text-extraction measurement.

Pure functions, so every test is a call and a comparison: no database and
no real article. The words below are written for the tests.
"""

import random

import pytest

from indexing.extraction_measurement import (
    HyphenVerdict,
    check_review_dir,
    html_word_forms,
    hyphen_verdict,
    line_end_splits,
    review_order,
    review_strata,
    split_kind,
)

# --- check_review_dir --------------------------------------------------------


@pytest.mark.parametrize(
    "place",
    ["repo", "repo/review", "outside/../repo/review"],
    ids=["the-repository", "inside-the-repository", "inside-by-a-detour"],
)
def test_check_review_dir_refuses_a_directory_inside_the_repository(tmp_path, place):
    (tmp_path / "repo").mkdir()

    with pytest.raises(ValueError, match="inside the repository"):
        check_review_dir(tmp_path / place, tmp_path / "repo")


def test_check_review_dir_refuses_a_directory_already_in_use(tmp_path):
    used = tmp_path / "review"
    used.mkdir()
    (used / "report.txt").write_text("")

    with pytest.raises(ValueError, match="not an empty directory"):
        check_review_dir(used, tmp_path / "repo")


def test_check_review_dir_accepts_a_new_or_empty_directory_outside(tmp_path):
    (tmp_path / "empty").mkdir()

    check_review_dir(tmp_path / "new", tmp_path / "repo")
    check_review_dir(tmp_path / "empty", tmp_path / "repo")


# --- line_end_splits ---------------------------------------------------------


@pytest.mark.parametrize(
    ("pages", "expected"),
    [
        (
            ["computa-\ntionally heavy", "and high-\ndimensional"],
            [("computa", "tionally"), ("high", "dimensional")],
        ),
        (["a state-of-the-\nart model"], [("the", "art")]),
        (["a-\nb-\nc"], [("a", "b"), ("b", "c")]),
        (["the end -\nnext", "pre- and post-training", "first line\nsecond line"], []),
    ],
    ids=["one-split-per-page", "split-in-a-chain", "fragment-in-two-splits", "not-splits"],
)
def test_line_end_splits_finds_each_word_split_at_a_line_end(pages, expected):
    assert line_end_splits(pages) == expected


# --- html_word_forms and split_kind -----------------------------------------

WORDS, PAIRS = html_word_forms(
    "Training is computationally heavy. A high-dimensional, state-of-the-art"
    " model needs co-operation and cooperation. GPT-4 is BERT-based."
)


def test_html_word_forms_gives_lowercase_words_and_hyphenated_pairs():
    assert {"training", "computationally", "high", "dimensional", "gpt"} <= WORDS
    assert {"high-dimensional", "state-of", "of-the", "the-art", "gpt-4"} <= PAIRS
    assert "state-of-the-art" not in PAIRS


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("computa", "tionally", "tex"),
        ("Train", "ing", "tex"),
        ("high", "dimensional", "compound"),
        ("the", "art", "compound"),
        ("co", "operation", "neutral"),
        ("retrie", "val", "unknown"),
        ("GPT", "4", "name"),
        ("BERT", "based", "name"),
        ("数据", "集", "other"),
    ],
    ids=[
        "joined-word-in-the-html",
        "joined-word-in-another-case",
        "hyphenated-word-in-the-html",
        "pair-inside-a-chain",
        "both-forms-in-the-html",
        "neither-form-in-the-html",
        "digit-after-the-split",
        "uppercase-before-the-split",
        "letters-without-case",
    ],
)
def test_split_kind_judges_a_split_by_the_html_text(before, after, expected):
    assert split_kind(before, after, WORDS, PAIRS) == expected


# --- hyphen_verdict ----------------------------------------------------------


@pytest.mark.parametrize(
    ("counts", "rule"),
    [
        ([(4, 1, 2)] * 20, "A"),
        ([(3, 1, 2)] * 20, "B"),
        ([(4, 0, 5)] * 20, "B"),
        ([(10, 0, 0), (0, 9, 0)], "B"),
        ([(100, 0, 0)] + [(0, 1, 0)] * 10, "B"),
        ([(0, 0, 3)], "B"),
    ],
    ids=[
        "tex-ahead-in-every-article",
        "tex-equal-to-compound-and-unknown",
        "unknown-outnumber-tex",
        "interval-reaches-below-half",
        "one-article-holds-the-tex-splits",
        "no-tex-or-compound-split",
    ],
)
def test_hyphen_verdict_chooses_a_only_when_both_conditions_hold(counts, rule):
    assert hyphen_verdict(counts, random.Random(0)).rule == rule


def test_hyphen_verdict_reports_the_counts_and_the_interval():
    assert hyphen_verdict([(4, 1, 2)] * 20, random.Random(0)) == HyphenVerdict(
        "A", 80, 20, 40, (pytest.approx(0.8), pytest.approx(0.8))
    )
    assert hyphen_verdict([(0, 0, 3)], random.Random(0)) == HyphenVerdict("B", 0, 0, 3, None)


# --- review_strata and review_order -----------------------------------------


def test_review_strata_cuts_the_html_pages_at_the_median_error_share():
    strata, cut = review_strata(
        {
            "a": ("html", 0.0),
            "b": ("html", 0.1),
            "c": ("html", 0.2),
            "d": ("html", 0.3),
            "e": ("pdf", 0.6),
        }
    )

    assert cut == 0.2
    assert strata == {
        "html-no-errors": ["a"],
        "html-few-errors": ["b", "c"],
        "html-many-errors": ["d"],
        "pdf": ["e"],
    }


def test_review_order_takes_one_page_from_each_stratum_in_turn():
    strata = {
        "html-no-errors": ["a1", "a2", "a3"],
        "html-few-errors": ["b1"],
        "html-many-errors": [],
        "pdf": ["d1", "d2"],
    }

    order = review_order(strata, random.Random(0), limit=5)

    assert [stratum for stratum, _ in order] == [
        "html-no-errors",
        "html-few-errors",
        "pdf",
        "html-no-errors",
        "pdf",
    ]
    assert all(arxiv_id in strata[stratum] for stratum, arxiv_id in order)
    assert len({arxiv_id for _, arxiv_id in order}) == 5


def test_review_order_draws_the_pages_of_a_stratum_at_random():
    ids = [f"2608.0000{n}" for n in range(1, 9)]

    order = [arxiv_id for _, arxiv_id in review_order({"pdf": ids}, random.Random(0))]

    assert sorted(order) == ids
    assert order != ids
