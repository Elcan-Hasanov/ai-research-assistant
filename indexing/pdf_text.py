"""Text from arXiv PDFs: one block per page, without the text the reader cannot see."""

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from pypdf import PageObject, PdfWriter
from pypdf.generic import ContentStream, FloatObject

from indexing.extracted_text import Block, Extraction, HiddenText, SmallText, normalize_text
from indexing.hidden_text import RECORDED_BELOW, Look, hidden_reasons

# Operators that change the fill color or the text rendering mode. pypdf hands
# text to the visitor only when the line, the font or the matrix changes, so a
# white word in the middle of a line would arrive inside a black piece. An
# identity matrix ("1 0 0 1 0 0 cm") before each of these ends the piece there
# and changes nothing else.
_STATE_OPERATORS = frozenset({b"g", b"rg", b"k", b"cs", b"sc", b"scn", b"Tr"})
_IDENTITY = [FloatObject(value) for value in (1, 0, 0, 1, 0, 0)]

# Text rendering modes that draw nothing: 3 (invisible) and 7 (clip only).
_INVISIBLE_MODES = frozenset({3, 7})

_DEVICE_SPACES = {"/DeviceGray": "gray", "/DeviceRGB": "rgb", "/DeviceCMYK": "cmyk"}

# arXiv prints this along the left margin of a PDF's first page.
_STAMP = re.compile(r"arXiv:\S+ \[[^\]]+\] \d{1,2} \w{3} \d{4}")

# Unicode's Latin ligatures, U+FB00 to U+FB06, and the letters they stand for.
_LIGATURES = {code: unicodedata.normalize("NFKC", chr(code)) for code in range(0xFB00, 0xFB07)}


def extract_pdf(pdf: bytes) -> Extraction:
    """The pages of a PDF as blocks, in page order.

    Each page with text is one block of kind "page", with anchor "page=N" and
    no section path. Text the reader cannot see goes to Extraction.hidden
    instead; kept text below RECORDED_BELOW of the body size is recorded in
    Extraction.small. arXiv's margin stamp and the lines repeated at the top
    or bottom of most pages are left out. The stored file is not changed:
    pypdf reads a copy made in memory.
    """
    lines, hidden, small = _read_pages(pdf)
    blocks: list[Block] = []
    for number, text in enumerate(lines, start=1):
        text = normalize_text(join_line_end_hyphens(text))
        if text:
            blocks.append(Block("page", (), f"page={number}", len(blocks), text))
    return Extraction(tuple(blocks), tuple(hidden), tuple(small))


def pdf_page_lines(pdf: bytes) -> list[str]:
    """Each page's text as extract_pdf reads it, before any word is joined.

    The line ends are still there, so a word split at a line end can be seen;
    the measurement of line-end hyphens counts them here. Hidden text, the
    margin stamp and the running lines are already left out, and ligatures
    are written out, as in extract_pdf. A page without text gives "".
    """
    lines, _, _ = _read_pages(pdf)
    return lines


def _read_pages(pdf: bytes) -> tuple[list[str], list[HiddenText], list[SmallText]]:
    """The visible text of every page with its line ends, and the hidden and small text."""
    writer = PdfWriter(clone_from=BytesIO(pdf))
    _cut_at_state_changes(writer)
    pages = [_pieces(page) for page in writer.pages]
    body = _body_size(pages)
    texts = []
    hidden: list[HiddenText] = []
    small: list[SmallText] = []
    for number, pieces in enumerate(pages, start=1):
        text, page_hidden, page_small = _page_text(pieces, body, f"page={number}")
        texts.append(text)
        hidden += page_hidden
        small += page_small
    lines = [expand_ligatures(text) for text in _without_running_lines(texts)]
    return lines, hidden, small


def expand_ligatures(text: str) -> str:
    """The text with each Latin ligature written out: "ﬁ" gives "fi".

    Only U+FB00 to U+FB06 change. NFKC would expand them too, but it would
    also turn "x²" into "x2" and "ℝ" into "R".
    """
    return text.translate(_LIGATURES)


@dataclass(frozen=True)
class _Piece:
    """A run of text that pypdf read with one look.

    color is "#RRGGBB", or "" when the color space does not tell it. size is
    the printed height in points. rotated is true when the baseline is not
    horizontal.
    """

    text: str
    color: str
    visible: bool
    size: float
    rotated: bool


def _cut_at_state_changes(writer: PdfWriter) -> None:
    """Adds the identity matrix before each color and text mode change.

    Every page's own content and every form a page draws, such as an
    included figure, are changed, since pypdf reads a form's text with the
    same visitor. Strings are read as bytes: read as text, they would reach
    the visitor undecoded, and a ligature such as code 0x0C ("fi") would come
    out as a control character.
    """
    seen: set[int] = set()
    for page in writer.pages:
        contents = page.get("/Contents")
        if contents is not None:
            content = ContentStream(contents, writer, "bytes")
            content.operations = _with_cuts(content.operations)
            page.replace_contents(content)
        _cut_forms(page.get("/Resources"), writer, seen)


def _cut_forms(resources: Any, writer: PdfWriter, seen: set[int]) -> None:
    if resources is None:
        return
    xobjects = resources.get_object().get("/XObject")
    if xobjects is None:
        return
    for reference in xobjects.get_object().values():
        form = reference.get_object()
        if id(form) in seen or form.get("/Subtype") != "/Form":
            continue
        seen.add(id(form))
        content = ContentStream(form, writer, "bytes")
        content.operations = _with_cuts(content.operations)
        form.set_data(content.get_data())
        _cut_forms(form.get("/Resources"), writer, seen)


def _with_cuts(operations: list[tuple[Any, bytes]]) -> list[tuple[Any, bytes]]:
    cut = []
    for operands, operator in operations:
        if operator in _STATE_OPERATORS:
            cut.append((_IDENTITY, b"cm"))
        cut.append((operands, operator))
    return cut


def _pieces(page: PageObject) -> list[_Piece]:
    reader = _PieceReader()
    page.extract_text(visitor_operand_before=reader.operator, visitor_text=reader.text)
    return reader.pieces


class _PieceReader:
    """Follows the fill color and the text mode while pypdf reads a page."""

    def __init__(self) -> None:
        self.pieces: list[_Piece] = []
        self._space = "gray"
        self._color = "#000000"
        self._mode = 0
        self._saved: list[tuple[str, str, int]] = []

    def operator(self, operator: bytes, operands: list[Any], cm: Any, tm: Any) -> None:
        if operator == b"q":
            self._saved.append((self._space, self._color, self._mode))
        elif operator == b"Q" and self._saved:
            self._space, self._color, self._mode = self._saved.pop()
        elif operator == b"g":
            self._space, self._color = "gray", fill_color("gray", operands)
        elif operator == b"rg":
            self._space, self._color = "rgb", fill_color("rgb", operands)
        elif operator == b"k":
            self._space, self._color = "cmyk", fill_color("cmyk", operands)
        elif operator == b"cs" and operands:
            self._space = _DEVICE_SPACES.get(operands[0], "named")
            self._color = "" if self._space == "named" else "#000000"
        elif operator in (b"sc", b"scn"):
            self._color = fill_color(self._space, operands)
        elif operator == b"Tr" and operands:
            self._mode = int(operands[0])

    def text(self, text: str, cm: Any, tm: Any, font: Any, font_size: float) -> None:
        if not text:
            return
        a, b, c, d = _combined(tm, cm)
        self.pieces.append(
            _Piece(
                text=text,
                color=self._color,
                visible=self._mode not in _INVISIBLE_MODES,
                size=abs(font_size) * math.hypot(c, d),
                rotated=abs(math.atan2(b, a)) > math.radians(1),
            )
        )


def fill_color(space: str, operands: list[Any]) -> str:
    """A fill color as "#RRGGBB", or "" when it cannot be told.

    space is "gray", "rgb", "cmyk" or "named". A named space, such as the
    ICC-based RGB of a word processor, is read by its number of components:
    three are RGB and four CMYK. A single component stays unknown, because
    in a spot color 1 is full ink, while in gray it is white.
    """
    values = [float(value) for value in operands if isinstance(value, (int, float))]
    if space == "named":
        space = {3: "rgb", 4: "cmyk"}.get(len(values), "")
    if space == "gray" and len(values) == 1:
        rgb = values * 3
    elif space == "rgb" and len(values) == 3:
        rgb = values
    elif space == "cmyk" and len(values) == 4:
        c, m, y, k = values
        rgb = [(1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k)]
    else:
        return ""
    return "#" + "".join(f"{round(min(max(value, 0.0), 1.0) * 255):02X}" for value in rgb)


def _combined(tm: Any, cm: Any) -> tuple[float, float, float, float]:
    """The text matrix times the current matrix, without the move.

    (a, b) is where the baseline points; the length of (c, d) is how much a
    letter's height is scaled. A 90-degree turn swaps the two, so measuring
    the height along (c, d) gives a turned letter its true size.
    """
    return (
        tm[0] * cm[0] + tm[1] * cm[2],
        tm[0] * cm[1] + tm[1] * cm[3],
        tm[2] * cm[0] + tm[3] * cm[2],
        tm[2] * cm[1] + tm[3] * cm[3],
    )


def _body_size(pages: list[list[_Piece]]) -> float:
    """The size the most characters of the document are printed at.

    Sizes are rounded to two decimals first, so 9.9626 and 9.96259 count as
    the same size.
    """
    characters: Counter[float] = Counter()
    for pieces in pages:
        for piece in pieces:
            count = len(piece.text.strip())
            if count:
                characters[round(piece.size, 2)] += count
    return characters.most_common(1)[0][0] if characters else 0.0


def _page_text(
    pieces: list[_Piece], body: float, anchor: str
) -> tuple[str, list[HiddenText], list[SmallText]]:
    """The page's text and the records of what was hidden or small."""
    parts = []
    hidden = []
    small = []
    for piece in pieces:
        if not piece.text.strip():
            parts.append(piece.text)
            continue
        if piece.rotated and _STAMP.fullmatch(normalize_text(piece.text)):
            continue
        size = piece.size / body if body else 0.0
        look = Look(color=piece.color, visible=piece.visible, size=size)
        reasons = hidden_reasons(look)
        if reasons:
            hidden.append(HiddenText(anchor, reasons, normalize_text(piece.text)))
            parts.append("\n" if "\n" in piece.text else " ")
            continue
        if look.size < RECORDED_BELOW:
            small.append(SmallText(anchor, round(look.size, 3), normalize_text(piece.text)))
        parts.append(piece.text)
    return "".join(parts), hidden, small


def _without_running_lines(texts: list[str]) -> list[str]:
    """The page texts without lines repeated at the top or bottom of most pages.

    Those lines are running headers and footers, such as "Preprint. Under
    review." or a page number. Digits are ignored when lines are compared,
    so "Page 2" and "Page 3" count as the same line. A line has to repeat on
    at least two pages and on half of them.
    """
    pages = [[line for line in text.split("\n") if line.strip()] for text in texts]
    needed = max(2, math.ceil(len(pages) / 2))
    firsts = Counter(_line_key(lines[0]) for lines in pages if lines)
    lasts = Counter(_line_key(lines[-1]) for lines in pages if lines)
    kept = []
    for lines in pages:
        if lines and firsts[_line_key(lines[0])] >= needed:
            lines = lines[1:]
        if lines and lasts[_line_key(lines[-1])] >= needed:
            lines = lines[:-1]
        kept.append("\n".join(lines))
    return kept


def _line_key(line: str) -> str:
    return re.sub(r"\d+", "#", normalize_text(line))


def join_line_end_hyphens(text: str) -> str:
    """Join a word split at a hyphen across a line end, keeping the hyphen.

    "high-" at a line end and "dimensional" on the next line become
    "high-dimensional". A hyphen with a space before it is a dash, so its
    line end stays. The kept hyphen is right for compounds such as
    "high-dimensional" and wrong for words TeX split itself, such as
    "computa-tionally". TeX's splits are the common kind in PDFs made by
    TeX, but the text comes from a PDF only when an article has no usable
    HTML, and arXiv takes a PDF without its source only when TeX did not
    make it; in those, every split the eye review saw was a compound.
    """
    return re.sub(r"(\S)-\n(\S)", r"\1-\2", text)
