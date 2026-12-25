from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfWriter

from indexing.article_text import ArticleText, extract_article_text, html_rejection

FIXTURES = Path(__file__).parent / "fixtures"

# A readable three-page PDF of synthetic text (Commit 3's fixture).
PDF = (FIXTURES / "pdflatex_article.pdf").read_bytes()
# Bytes that are not a PDF: extract_pdf raises PdfReadError.
NOT_A_PDF = b"not a pdf"
# A page without LaTeXML's article element, such as an error page.
NOT_AN_ARTICLE = b"<html><body><p>Not found</p></body></html>"
# The article element is there but holds no text: zero blocks.
EMPTY_ARTICLE = b'<article class="ltx_document"></article>'
# LaTeXML's mark for a macro it could not convert; put it beside other text.
ERROR = '<span class="ltx_ERROR undefined">\\foo</span>'
# A paragraph whose block carries a conversion error.
ERROR_PARAGRAPH = f"Some paragraph text {ERROR}"


def _blank_pdf() -> bytes:
    """A valid one-page PDF with no text on it: zero blocks."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


BLANK_PDF = _blank_pdf()


def page(abstract: str, *paragraphs: str) -> bytes:
    """A LaTeXML-like page: an abstract block, then one block per paragraph.

    A paragraph that holds ERROR beside other text becomes a block with a
    conversion error. Empty text gives no block.
    """
    paras = "".join(
        f'<div class="ltx_para" id="S1.p{n}"><p class="ltx_p">{text}</p></div>'
        for n, text in enumerate(paragraphs, start=1)
    )
    return (
        '<article class="ltx_document">'
        f'<div class="ltx_abstract"><p class="ltx_p">{abstract}</p></div>'
        f"{paras}</article>"
    ).encode()


def no_text(rejected, reason, error_share=None, abstract_found=None) -> ArticleText:
    """The result for an article that ends with no text."""
    return ArticleText(None, None, rejected, reason, error_share, abstract_found)


def test_extract_article_text_uses_an_html_page_that_passes_r1():
    result = extract_article_text(page("abstract", "para1", "para2"), PDF, "abstract")

    assert (result.source, result.html_rejected, result.no_text_reason) == ("html", (), None)
    assert result.extraction is not None
    assert (result.error_share, result.abstract_found) == (0.0, 1.0)


@pytest.mark.parametrize(
    ("html", "abstract", "rejected"),
    [
        (None, "abstract", ("no html",)),
        (NOT_AN_ARTICLE, "abstract", ("not a latexml article",)),
        (EMPTY_ARTICLE, "abstract", ("no blocks",)),
        (page("abstract", ERROR_PARAGRAPH), "abstract", ("too many errors",)),
        (page("abstract"), "something else entirely", ("abstract not found",)),
        (
            page("A", ERROR_PARAGRAPH, ERROR_PARAGRAPH),
            "A B C D E",
            ("too many errors", "abstract not found"),
        ),
    ],
    ids=[
        "no-html",
        "not-a-latexml-article",
        "no-blocks",
        "too-many-errors",
        "abstract-not-found",
        "both-r1-signals",
    ],
)
def test_extract_article_text_falls_to_the_pdf_and_says_why(html, abstract, rejected):
    result = extract_article_text(html, PDF, abstract)

    assert (result.source, result.html_rejected) == ("pdf", rejected)
    assert result.extraction is not None


@pytest.mark.parametrize(
    ("html", "abstract", "reasons"),
    [
        (page("abstract", "para1"), "abstract", ()),
        (None, "abstract", ("no html",)),
        (EMPTY_ARTICLE, "abstract", ("no blocks",)),
        (
            page("A", ERROR_PARAGRAPH, ERROR_PARAGRAPH),
            "A B C D E",
            ("too many errors", "abstract not found"),
        ),
    ],
    ids=["usable-page", "no-html", "no-blocks", "both-r1-signals"],
)
def test_html_rejection_names_extraction_s_reasons_and_none_for_a_usable_page(
    html, abstract, reasons
):
    """Acquisition fetches a PDF exactly when this is not empty, so it has to
    agree with where extraction takes the text from."""
    assert html_rejection(html, abstract) == reasons
    assert (extract_article_text(html, PDF, abstract).source == "html") is (reasons == ())


@pytest.mark.parametrize(
    ("html", "abstract", "source"),
    [
        (page("abstract", "para1", "para2", "para3", ERROR_PARAGRAPH), "abstract", "html"),
        (page("abstract", "para1", "para2", ERROR_PARAGRAPH), "abstract", "html"),
        (page("abstract", "p1", "p2", ERROR_PARAGRAPH, ERROR_PARAGRAPH), "abstract", "pdf"),
        (page("A B", "C", "D"), "A B C D E", "html"),
        (page("A", "B", "C"), "A B C D E", "pdf"),
    ],
    ids=[
        "errors-below-a-quarter",
        "errors-at-a-quarter",
        "errors-above-a-quarter",
        "abstract-found-at-80-percent",
        "abstract-found-below-80-percent",
    ],
)
def test_extract_article_text_applies_r1_at_its_thresholds(html, abstract, source):
    assert extract_article_text(html, PDF, abstract).source == source


@pytest.mark.parametrize(
    ("html", "pdf", "expected"),
    [
        (None, None, no_text(("no html",), "no pdf")),
        (
            page("abstract", "p1", "p2", ERROR_PARAGRAPH, ERROR_PARAGRAPH),
            None,
            no_text(("too many errors",), "no pdf", 0.4, 1.0),
        ),
        (NOT_AN_ARTICLE, NOT_A_PDF, no_text(("not a latexml article",), "pdf unreadable")),
        (NOT_AN_ARTICLE, BLANK_PDF, no_text(("not a latexml article",), "pdf has no text")),
    ],
    ids=["no-files", "r1-fails-and-no-pdf", "pdf-unreadable", "pdf-has-no-text"],
)
def test_extract_article_text_says_why_an_article_has_no_text(html, pdf, expected):
    assert extract_article_text(html, pdf, "abstract") == expected


@pytest.mark.parametrize(
    ("page_text", "abstract", "found"),
    [
        ("Answers were obtained after retraining the network.", "We train a net", 0.0),
        ("we study retrieval", "We Study RETRIEVAL", 1.0),
    ],
    ids=["word-inside-a-longer-word", "word-in-another-case"],
)
def test_extract_article_text_finds_abstract_words_as_whole_words_in_any_case(
    page_text, abstract, found
):
    assert extract_article_text(page(page_text), PDF, abstract).abstract_found == found
