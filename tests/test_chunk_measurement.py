"""The rules of the chunking measurement.

Pure functions, so every test is a call and a comparison: no database and no
real article. The tests count tokens as words, one per word plus [CLS] and
[SEP]. With the title "T" and a window of 20, a chunk's text has 17.
"""

from dataclasses import replace
from pathlib import Path

import pytest

from indexing.chunk_measurement import (
    corpus_estimate,
    find_cuts,
    formula_at,
    holds_text,
    measure_article,
    over_window,
    run_digest,
)
from indexing.chunking import chunk_article
from indexing.extracted_text import Block

HTML = (Path(__file__).parent / "fixtures" / "latexml_article.html").read_bytes()
# The page's own abstract: R1 rejects a page the API's abstract is not found in.
ABSTRACT = "We study retrieval with $k$ neighbours."


def _count(text):
    return len(text.split()) + 2


def _block(order, text, kind="paragraph"):
    return Block(kind=kind, section_path=(), anchor=f"S0.p{order}", order=order, text=text)


def _chunks(blocks, source="html"):
    return chunk_article(
        arxiv_id="2608.00001",
        version=1,
        title="T",
        abstract="",
        source=source,
        blocks=blocks,
        count_tokens=_count,
        max_tokens=20,
    )


def _measure(html=None, abstract=ABSTRACT, count=_count, max_tokens=60):
    return measure_article(
        arxiv_id="2608.00001",
        version=1,
        title="T",
        abstract=abstract,
        html=html,
        pdf=None,
        count_tokens=count,
        max_tokens=max_tokens,
    )


# --- measure_article ----------------------------------------------------------


def test_measure_article_chunks_a_page_and_finds_its_text_covered():
    article = _measure(html=HTML)

    assert (article.source, article.failure, article.covered) == ("html", None, True)
    assert article.blocks > len(article.chunks) > 1


def test_measure_article_chunks_the_abstract_of_a_version_without_text():
    article = _measure()

    assert (article.source, article.no_text_reason) == ("abstract", "no pdf")
    assert article.covered is True
    assert [chunk.text for chunk in article.chunks] == [ABSTRACT]


@pytest.mark.parametrize("html", [HTML, None], ids=["page", "abstract"])
def test_measure_article_finds_the_text_a_chunker_loses(monkeypatch, html):
    def losing_chunk_article(**arguments):
        return chunk_article(**arguments)[:-1]

    monkeypatch.setattr("indexing.chunk_measurement.chunk_article", losing_chunk_article)

    assert _measure(html=html).covered is False


def test_measure_article_leaves_out_the_cuts_of_an_abstract():
    abstract = "Aa bb cc dd ee ff gg hh ii. Jj kk ll mm nn oo pp qq."

    article = _measure(abstract=abstract, max_tokens=16)

    assert (len(article.chunks), article.covered, article.cuts) == (2, True, ())


def test_measure_article_records_an_error_instead_of_raising_it():
    def count_characters(text):
        return len("".join(text.split())) + 2

    article = _measure(html=HTML, count=count_characters, max_tokens=12)

    assert article.failure.startswith("ValueError: block 2 at #: ")
    assert (article.source, article.chunks, article.covered) == (None, (), None)


# --- the rules ----------------------------------------------------------------


def test_over_window_gives_only_the_chunks_past_the_window():
    (chunk,) = _chunks([_block(0, "one two")])

    assert over_window([chunk], max_tokens=chunk.tokens) == []
    assert over_window([chunk], max_tokens=chunk.tokens - 1) == [chunk]


@pytest.mark.parametrize(
    ("texts", "held"),
    [
        (["one two", "three"], True),
        (["one two", "three", "four"], False),
        (["one two"], False),
        (["three", "one two"], False),
    ],
    ids=["all-once-in-order", "text-lost", "text-added", "another-order"],
)
def test_holds_text_wants_every_text_once_and_in_order(texts, held):
    chunks = _chunks([_block(0, "one two"), _block(1, "three")])

    assert holds_text(chunks, texts) is held


def test_run_digest_changes_with_any_field_and_with_the_order():
    first, second = _chunks([_block(0, "one", kind="abstract"), _block(1, "two")])
    digest = run_digest([first, second])

    assert digest == run_digest([replace(first), replace(second)])
    assert digest != run_digest([second, first])
    assert digest != run_digest([first, replace(second, anchors=("S9.p9",))])


@pytest.mark.parametrize(
    ("kind", "text", "place"),
    [
        ("paragraph", "Aa bb cc dd ee ff gg hh ii. Jj kk ll mm nn oo pp qq rr ss.", "sentences"),
        ("table", "a1 | b1 | c1 ; a2 | b2 | c2 ; a3 | b3 | c3 ; a4 | b4 | c4", "rows"),
        ("paragraph", " ".join(f"w{i}" for i in range(20)), "words"),
    ],
    ids=["sentences", "rows", "words"],
)
def test_find_cuts_says_what_a_cut_stands_between(kind, text, place):
    blocks = [_block(0, text, kind=kind)]

    (cut,) = find_cuts(_chunks(blocks), blocks)

    assert (cut.place, f"{cut.before.text} {cut.after.text}") == (place, text)


def test_find_cuts_counts_only_cuts_inside_a_block():
    # Three of the chunks' boundaries lie between blocks, one inside the third.
    blocks = [
        _block(0, " ".join(["a"] * 10)),
        _block(1, " ".join(["b"] * 10)),
        _block(2, " ".join(["c"] * 20)),
        _block(3, " ".join(["d"] * 10)),
    ]
    chunks = _chunks(blocks)

    (cut,) = find_cuts(chunks, blocks)

    assert len(chunks) == 5
    assert (cut.before.first_block, cut.after.first_block) == (2, 2)


@pytest.mark.parametrize(
    ("source", "kind", "formula"),
    [("html", "paragraph", "$" + " + ".join("abcdefghij") + "$"), ("pdf", "page", None)],
    ids=["html", "pdf-has-no-formulas"],
)
def test_find_cuts_gives_the_formula_a_cut_lies_inside(source, kind, formula):
    blocks = [_block(0, "We set $" + " + ".join("abcdefghij") + "$ here", kind=kind)]

    (cut,) = find_cuts(_chunks(blocks, source=source), blocks)

    assert cut.formula == formula


@pytest.mark.parametrize(
    ("before", "formula"),
    [("+ b", "$a + b$"), ("or", None), ("5 and", None), ("now", None)],
    ids=["inside", "between-two-formulas", "after-a-dollar-sign", "after-the-last"],
)
def test_formula_at_reads_dollar_signs_as_tex_does(before, formula):
    text = r"It costs \$5 and $a + b$ or $c$ now"

    assert formula_at(text, text.index(before)) == formula


def test_corpus_estimate_gives_the_mean_and_its_interval_for_the_corpus():
    # Mean 20, standard deviation 10: 1.96 * 10 / sqrt(3) = 11.32 to each side.
    assert corpus_estimate([10, 20, 30], articles=100) == (2000, 868, 3132)
