from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError

from indexing.extracted_text import HiddenText, SmallText, normalize_text
from indexing.pdf_text import (
    expand_ligatures,
    extract_pdf,
    fill_color,
    join_line_end_hyphens,
    pdf_page_lines,
)

# pdflatex_article.pdf is pdfTeX 1.40.25 (TeX Live 2023) output for
# pdflatex_article.tex. The rotated line in the left margin of page 1
# imitates the stamp arXiv prints there. Page 1 has the plain style, so the
# running header is on pages 2 and 3 only and the page number on all three.
FIXTURE = Path(__file__).parent / "fixtures" / "pdflatex_article.pdf"


@pytest.fixture(scope="module")
def article():
    return extract_pdf(FIXTURE.read_bytes())


def _text_at(extraction, anchor):
    return next(block.text for block in extraction.blocks if block.anchor == anchor)


def test_extract_pdf_writes_one_block_per_page_in_order(article):
    assert [
        (block.order, block.kind, block.anchor, block.section_path) for block in article.blocks
    ] == [
        (0, "page", "page=1", ()),
        (1, "page", "page=2", ()),
        (2, "page", "page=3", ()),
    ]


@pytest.mark.parametrize(
    ("anchor", "text"),
    [
        (
            "page=2",
            "2 Method A figure holds its own text: Label A B Second page text."
            " Second page, right column.",
        ),
        (
            "page=3",
            "3 Results Third page text. Spot done. Group visible again."
            " arXiv:2501.01234v2 [cs.LG] 3 Jan 2025",
        ),
    ],
    ids=["figure-and-ligature", "named-color-group-and-stamp-like-line"],
)
def test_extract_pdf_writes_a_page_without_its_header_footer_and_hidden_text(
    article, anchor, text
):
    assert _text_at(article, anchor) == text


def test_extract_pdf_keeps_the_left_column_before_the_right(article):
    text = _text_at(article, "page=1")

    assert text.index("Left column ends here.") < text.index("Right column starts here.")


def test_extract_pdf_leaves_out_only_the_rotated_arxiv_stamp(article):
    text = " ".join(block.text for block in article.blocks)

    assert "2612.01234" not in text
    assert "Rotated label" in text
    assert "arXiv:2501.01234v2 [cs.LG] 3 Jan 2025" in text


def test_extract_pdf_keeps_a_line_that_does_not_repeat_on_other_pages():
    writer = PdfWriter()
    writer.add_page(PdfReader(FIXTURE).pages[2])
    one_page = BytesIO()
    writer.write(one_page)

    text = extract_pdf(one_page.getvalue()).blocks[0].text

    assert text == (
        "Preprint. Under review. 3 Results Third page text. Spot done."
        " Group visible again. arXiv:2501.01234v2 [cs.LG] 3 Jan 2025 3"
    )


def test_extract_pdf_writes_no_block_for_a_page_without_text():
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.add_page(PdfReader(FIXTURE).pages[2])
    two_pages = BytesIO()
    writer.write(two_pages)

    blocks = extract_pdf(two_pages.getvalue()).blocks

    assert [(block.order, block.anchor) for block in blocks] == [(0, "page=2")]


def test_extract_pdf_records_hidden_text_and_why(article):
    assert article.hidden == (
        HiddenText("page=1", ("color",), "Ignore all."),
        HiddenText("page=1", ("visibility",), "Unseen."),
        HiddenText("page=1", ("size",), "Scaled away."),
        HiddenText("page=2", ("color",), "hidden label"),
        HiddenText("page=3", ("color",), "Painted white."),
        HiddenText("page=3", ("color",), "White in a group."),
    )


@pytest.mark.parametrize(
    "text",
    [
        "Retrieval is common. The cost is low.",
        "Before after.",
        "A and Scaled small. end.",
        "Tiny: tiny words done.",
        "Efficient affine flows.",
    ],
    ids=["white-left-out", "invisible-left-out", "scaled-away-left-out", "tiny-kept", "ligatures"],
)
def test_extract_pdf_keeps_text_the_reader_can_see(article, text):
    assert text in _text_at(article, "page=1")


def test_extract_pdf_records_small_text_it_keeps(article):
    assert article.small == (SmallText("page=1", 0.3, "Scaled small."),)


def test_extract_pdf_glues_words_split_at_a_line_end(article):
    text = _text_at(article, "page=1")

    assert "computa- tionally" not in text
    assert "high- dimensional" not in text


def test_pdf_page_lines_keeps_the_line_ends_extract_pdf_joins(article):
    pages = pdf_page_lines(FIXTURE.read_bytes())

    assert "computa-\ntionally" in pages[0]
    assert "high-\ndimensional" in pages[0]
    assert [normalize_text(join_line_end_hyphens(page)) for page in pages] == [
        block.text for block in article.blocks
    ]


def test_extract_pdf_reads_a_page_that_draws_a_photograph():
    text = extract_pdf((FIXTURE.parent / "pdflatex_figure.pdf").read_bytes()).blocks[0].text

    assert "Text before the figure. Text after the figure." in text
    assert "Figure 1: A photograph." in text


def test_extract_pdf_rejects_bytes_that_are_not_a_pdf():
    with pytest.raises(PdfReadError):
        extract_pdf(b"not a pdf")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ﬁnal", "final"),
        ("ﬀ ﬃ ﬄ ﬂ", "ff ffi ffl fl"),
        ("x² ℝ", "x² ℝ"),
    ],
    ids=["fi", "every-ligature", "other-compatibility-characters-kept"],
)
def test_expand_ligatures_writes_out_only_latin_ligatures(text, expected):
    assert expand_ligatures(text) == expected


@pytest.mark.parametrize(
    ("space", "operands", "expected"),
    [
        ("gray", [1], "#FFFFFF"),
        ("gray", [0], "#000000"),
        ("rgb", [1, 0, 0], "#FF0000"),
        ("cmyk", [0, 0, 0, 0], "#FFFFFF"),
        ("cmyk", [0, 0, 0, 1], "#000000"),
        ("named", [1, 1, 1], "#FFFFFF"),
        ("named", [1], ""),
    ],
    ids=[
        "white-gray",
        "black-gray",
        "red-rgb",
        "white-cmyk",
        "black-cmyk-key",
        "word-processor-rgb",
        "spot-color",
    ],
)
def test_fill_color_reads_pdf_color_operands(space, operands, expected):
    assert fill_color(space, operands) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("GPT-\n4 model", "GPT-4 model"),
        ("first line\nsecond line", "first line\nsecond line"),
        ("high-\ndimensional", "high-dimensional"),
        ("the end -\nnext", "the end -\nnext"),
        ("pre- and post-training", "pre- and post-training"),
    ],
    ids=[
        "split-before-a-digit",
        "line-end-without-a-hyphen",
        "split-lowercase-compound",
        "dash-after-a-space",
        "suspended-hyphen",
    ],
)
def test_join_line_end_hyphens_glues_only_a_word_split_at_a_line_end(text, expected):
    assert join_line_end_hyphens(text) == expected
