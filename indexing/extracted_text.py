import unicodedata
from dataclasses import dataclass
from typing import Literal


def normalize_text(text: str) -> str:
    """NFC, single spaces and no NUL, which PostgreSQL's text type rejects."""
    return " ".join(unicodedata.normalize("NFC", text.replace("\x00", "")).split())


BlockKind = Literal[
    "front_matter",
    "abstract",
    "paragraph",
    "footnote",
    "figure_caption",
    "table",
    "algorithm",
    "reference",
    "page",
]


@dataclass(frozen=True)
class Block:
    """One unit of an article's text and its place in the article.

    The anchor is what follows "#" in a link to the stored file. On an HTML
    page it is an element id, so a citation can link to
    https://arxiv.org/html/{arxiv_id}v{version}#{anchor}; an empty anchor
    points at the top of the page. A PDF has no ids, so each page is one
    block of kind "page" and its anchor is "page=N", as in
    https://arxiv.org/pdf/{arxiv_id}v{version}#page=N.
    """

    kind: BlockKind
    section_path: tuple[str, ...]
    anchor: str
    order: int
    text: str


@dataclass(frozen=True)
class HiddenText:
    """Text the reader cannot see, kept out of every block."""

    anchor: str
    reasons: tuple[str, ...]
    text: str


@dataclass(frozen=True)
class SmallText:
    """Text kept in a block although it prints below LaTeX's smallest size.

    The size is a share of the normal text size. Records exist for the
    extraction measurement, which reads them before the threshold is trusted.
    """

    anchor: str
    size: float
    text: str


@dataclass(frozen=True)
class Extraction:
    """What extraction found in one article version.

    error_blocks holds the order of every block with a LaTeXML conversion
    error. unplaced counts the characters of article text that no block
    took, by the class of the element that held them.
    """

    blocks: tuple[Block, ...]
    hidden: tuple[HiddenText, ...] = ()
    small: tuple[SmallText, ...] = ()
    error_blocks: tuple[int, ...] = ()
    unplaced: tuple[tuple[str, int], ...] = ()
