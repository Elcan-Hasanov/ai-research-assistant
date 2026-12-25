"""Which stored file an article version's text comes from, and why.

The HTML is the primary source. A page falls to the PDF when it is not a
LaTeXML article, gives no blocks or fails R1. When the PDF is missing or
unusable too, the article has no text and the result says why.
"""

import re
from dataclasses import dataclass
from typing import Literal

from pypdf.errors import PdfReadError

from indexing.extracted_text import Extraction
from indexing.html_text import extract_html
from indexing.pdf_text import extract_pdf

# R1, written before the measurement. A page falls to the PDF when more than
# this share of its blocks carry a LaTeXML conversion error...
ERRORS_ABOVE = 0.25
# ...or when less than this share of the API abstract's words is found in it.
FOUND_BELOW = 0.80

# The reasons R1 gives, one for each signal.
TOO_MANY_ERRORS = "too many errors"
ABSTRACT_NOT_FOUND = "abstract not found"

_WORD = re.compile(r"\w+")


@dataclass(frozen=True)
class ArticleText:
    """The text chosen for one article version, or why there is none.

    extraction is None exactly when source is None. html_rejected lists why
    the HTML was not used and is empty when it was; no_text_reason says why
    there is no text at all. error_share and abstract_found are R1's signals,
    set for every HTML page that gave blocks, whatever the outcome.
    """

    source: Literal["html", "pdf"] | None
    extraction: Extraction | None
    html_rejected: tuple[str, ...]
    no_text_reason: str | None
    error_share: float | None
    abstract_found: float | None


def _words(text: str) -> set[str]:
    """The distinct words of a text, lowercased."""
    return set(_WORD.findall(text.lower()))


def abstract_found_share(abstract: str, extraction: Extraction) -> float:
    """Share of the abstract's distinct words that appear as words in the text.

    The whole extracted text is searched, not only the abstract blocks: an
    abstract written as a section arrives as paragraphs.
    """
    wanted = _words(abstract)
    found = _words(" ".join(block.text for block in extraction.blocks))
    return len(wanted & found) / len(wanted)


def html_rejection(html: bytes | None, abstract: str) -> tuple[str, ...]:
    """Why an article's text cannot come from its HTML; empty when it can.

    Acquisition asks this before it fetches a PDF. The answer is
    extract_article_text's own, so what is fetched and what is read follow
    one set of rules.
    """
    return extract_article_text(html, None, abstract).html_rejected


def extract_article_text(
    html: bytes | None, pdf: bytes | None, abstract: str
) -> ArticleText:
    """Extract an article version's text from its HTML, else from its PDF.

    html and pdf are the stored contents, None where arXiv has none in that
    format. abstract is the API's abstract and is never empty.
    """
    error_share = found = None
    if html is None:
        rejected = ("no html",)
    else:
        try:
            page = extract_html(html)
        except ValueError:
            page = None
        if page is None:
            rejected = ("not a latexml article",)
        elif not page.blocks:
            rejected = ("no blocks",)
        else:
            error_share = len(page.error_blocks) / len(page.blocks)
            found = abstract_found_share(abstract, page)
            rejected = tuple(
                reason
                for failed, reason in (
                    (error_share > ERRORS_ABOVE, TOO_MANY_ERRORS),
                    (found < FOUND_BELOW, ABSTRACT_NOT_FOUND),
                )
                if failed
            )
            if not rejected:
                return ArticleText("html", page, (), None, error_share, found)

    if pdf is None:
        return ArticleText(None, None, rejected, "no pdf", error_share, found)
    try:
        extraction = extract_pdf(pdf)
    except PdfReadError:
        return ArticleText(None, None, rejected, "pdf unreadable", error_share, found)
    if not extraction.blocks:
        return ArticleText(None, None, rejected, "pdf has no text", error_share, found)
    return ArticleText("pdf", extraction, rejected, None, error_share, found)
