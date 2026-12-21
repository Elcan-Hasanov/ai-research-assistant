"""Text from arXiv's LaTeXML HTML: formulas, inline styles and blocks."""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from functools import partial

from bs4 import BeautifulSoup, NavigableString, Tag
from bs4.element import PreformattedString

from indexing.extracted_text import (
    Block,
    BlockKind,
    Extraction,
    HiddenText,
    SmallText,
    normalize_text,
)
from indexing.hidden_text import RECORDED_BELOW, Look, hidden_reasons

def math_to_tex(math: Tag) -> str:
    """The formula once, as TeX between dollar signs.

    LaTeXML writes the formula's TeX in the alttext attribute of every <math>
    element and breaks long TeX lines with "%" and a newline. In TeX, "%" hides
    the rest of its line, so the pair is removed here, before whitespace is
    collapsed. Other newlines stand for a space and stay.

    A <math> element without alttext raises KeyError: LaTeXML writes it on
    every formula, so a missing one is a broken assumption, not a case to hide.
    """
    tex = math["alttext"]
    return "$" + tex.replace("%\n", "") + "$"


def style_properties(style: str) -> dict[str, str]:
    """The declarations of a style attribute, by property name.

    "color:#FFFFFF;background-color:#FFFF00;" gives
    {"color": "#FFFFFF", "background-color": "#FFFF00"}.
    Written for LaTeXML's inline styles, whose values hold no ":" or ";".
    A general CSS parser would have to handle both.
    """
    properties: dict[str, str] = {}
    for declaration in style.split(";"):
        name, _, value = declaration.partition(":")
        if value.strip():
            properties[name.strip()] = value.strip()
    return properties


def font_size_factor(value: str | None) -> float:
    """An element's font size as a share of its parent's: "35%" gives 0.35.

    LaTeXML writes font sizes as percentages; any other value counts as no
    change.
    """
    if value is None or not value.endswith("%"):
        return 1.0
    return float(value[:-1]) / 100


_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_SCALE = re.compile(rf"scale\(\s*({_NUMBER})\s*(?:,\s*({_NUMBER})\s*)?\)")


def transform_scale(value: str | None) -> float:
    """How much a CSS transform resizes text, from every scale() in it.

    Each scale() counts with its smaller axis: text squeezed in one direction
    is as unreadable as text shrunk in both. Moves and rotations leave the
    size alone.
    """
    factor = 1.0
    for x, y in _SCALE.findall(value or ""):
        factor *= min(abs(float(x)), abs(float(y or x)))
    return factor


def extract_html(html: bytes | str) -> Extraction:
    """The blocks of an arXiv HTML page, in reading order.

    Only the article element is read, so the page's navigation and footer
    stay out. Text the reader cannot see goes to Extraction.hidden instead of
    a block; footnotes become blocks of their own after their paragraph.
    """
    article = BeautifulSoup(html, "lxml").find("article", class_="ltx_document")
    if article is None:
        raise ValueError("the page has no LaTeXML article element")
    walker = _Walker()
    walker.walk(article, path=(), look=Look(), anchor="", container=None)
    return walker.result()


# Elements that start a new line on the page; their text is kept apart from
# the text around them.
_BLOCK_LEVEL = frozenset(
    {
        "blockquote", "br", "dd", "div", "dl", "dt", "figcaption", "figure",
        "h1", "h2", "h3", "h4", "h5", "h6", "li", "ol", "p", "pre", "section",
        "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
    }
)
_FRONT_MATTER = frozenset(
    {"ltx_title_document", "ltx_authors", "ltx_dates", "ltx_keywords", "ltx_classification"}
)
# Containers whose title names the blocks inside them, like a section's.
_TITLED = frozenset({"ltx_theorem", "ltx_proof"})
# Marks and controls that are not the article's text: a footnote's number,
# a listing's download link and line numbers, and the "Cited by" back-links
# LaTeXML adds to a reference.
_NOT_TEXT = frozenset(
    {"ltx_note_mark", "ltx_tag_note", "ltx_listing_data", "ltx_tag_listingline", "ltx_bib_cited"}
)
# arXiv's converter, LaTeXML oxide, marks an algorithm with this class alone.
_ALGORITHM = frozenset({"ltx_float_algorithm", "ltx_algorithm"})
# The label LaTeXML writes before a reference's links.
_LINKS_LABEL = "External Links:"


class _Walker:
    """Walks one article and collects its blocks and measurement records."""

    def __init__(self) -> None:
        self.blocks: list[Block] = []
        self.hidden: list[HiddenText] = []
        self.small: list[SmallText] = []
        self.error_blocks: list[int] = []
        self.unplaced: Counter[str] = Counter()
        self._notes: list[tuple[Tag, Look]] = []
        self._errors = 0

    def result(self) -> Extraction:
        return Extraction(
            blocks=tuple(self.blocks),
            hidden=tuple(self.hidden),
            small=tuple(self.small),
            error_blocks=tuple(self.error_blocks),
            unplaced=tuple(sorted(self.unplaced.items())),
        )

    def walk(
        self,
        element: Tag,
        path: tuple[str, ...],
        look: Look,
        anchor: str,
        container: str | None,
        skip: Tag | None = None,
    ) -> None:
        for child in element.children:
            if child is skip:
                continue
            if isinstance(child, Tag):
                self._visit(child, path, look, anchor, container)
            elif _is_text(child) and child.strip():
                reasons = hidden_reasons(look)
                if reasons:
                    self._hide(anchor, reasons, child)
                else:
                    self.unplaced[container or _name(element)] += len(child.strip())

    def _visit(
        self,
        element: Tag,
        path: tuple[str, ...],
        look: Look,
        anchor: str,
        container: str | None,
    ) -> None:
        look = _look(element, look)
        classes = set(element.get("class", []))
        anchor = element.get("id", anchor)
        if element.name == "section" or classes & _TITLED:
            title = _title_of(element)
            if title is not None:
                path = path + (normalize_text(self._text(title, _look(title, look), anchor)),)
            self.walk(element, path, look, anchor, None, skip=title)
        elif classes & _FRONT_MATTER:
            self._emit("front_matter", (), "", partial(self._text, element, look, ""))
        elif "ltx_abstract" in classes:
            text = partial(self._text, element, look, "", skip=_title_of(element))
            self._emit("abstract", (), "", text)
        elif "ltx_para" in classes:
            self._emit("paragraph", path, anchor, partial(self._text, element, look, anchor))
        elif "ltx_bibitem" in classes:
            self._emit("reference", path, anchor, partial(self._text, element, look, anchor))
        elif element.name == "figure":
            self._figure(element, classes, path, look, anchor)
        else:
            self.walk(element, path, look, anchor, container or _name(element))

    def _figure(
        self, figure: Tag, classes: set[str], path: tuple[str, ...], look: Look, anchor: str
    ) -> None:
        def captions() -> list[str]:
            return [
                self._text(caption, _look_along(caption, figure, look), anchor)
                for caption in figure.find_all("figcaption")
            ]

        def table() -> str:
            return " ".join([*captions(), self._rows(figure, look, anchor)])

        def algorithm() -> str:
            parts = [*captions(), *self._lines(figure, look, anchor)]
            return " ; ".join(part for part in parts if part.strip())

        if "ltx_table" in classes:
            self._emit("table", path, anchor, table)
        elif classes & _ALGORITHM:
            self._emit("algorithm", path, anchor, algorithm)
        else:
            self._emit("figure_caption", path, anchor, lambda: " ".join(captions()))
        self._count_untaken(figure)

    def _count_untaken(self, figure: Tag) -> None:
        """Counts the figure's text that its block did not take, such as a body."""
        taken = [
            *figure.find_all("figcaption"),
            *figure.find_all(_is_row),
            *figure.find_all(class_="ltx_listingline"),
        ]
        taken_ids = {id(element) for element in taken}
        for string in figure.find_all(string=True):
            if _is_text(string) and string.strip():
                if not any(id(parent) in taken_ids for parent in string.parents):
                    self.unplaced[_name(figure)] += len(string.strip())

    def _rows(self, container: Tag, look: Look, anchor: str) -> str:
        """The rows of the tables in container: cells joined by " | ", rows by " ; ".

        LaTeXML writes a table with tr and td elements, or, inside a line of
        text, with spans of the classes ltx_tr and ltx_td; both are read. The
        rows of a table inside a cell come with that cell's text, not again.
        """
        rows = []
        for row in container.find_all(_is_row):
            if _inside_cell(row, container):
                continue
            cells = [
                normalize_text(self._text(cell, _look_along(cell, container, look), anchor))
                for cell in row.find_all(_is_cell, recursive=False)
            ]
            if any(cells):
                rows.append(" | ".join(cells))
        return " ; ".join(rows)

    def _lines(self, figure: Tag, look: Look, anchor: str) -> list[str]:
        return [
            self._text(line, _look_along(line, figure, look), anchor)
            for line in figure.find_all(class_="ltx_listingline")
        ]

    def _emit(
        self, kind: BlockKind, path: tuple[str, ...], anchor: str, build: Callable[[], str]
    ) -> None:
        self._notes, self._errors = [], 0
        text = normalize_text(build())
        notes, errors = self._notes, self._errors
        if text:
            if errors:
                self.error_blocks.append(len(self.blocks))
            self.blocks.append(Block(kind, path, anchor, len(self.blocks), text))
        for note, note_look in notes:
            note_anchor = note.get("id", anchor)
            content = note.find(class_="ltx_note_content") or note
            content_look = _look_along(content, note, note_look)
            build = partial(self._text, content, content_look, note_anchor)
            self._emit("footnote", path, note_anchor, build)

    def _text(self, element: Tag, look: Look, anchor: str, skip: Tag | None = None) -> str:
        parts = []
        for child in element.children:
            if child is skip:
                continue
            if isinstance(child, Tag):
                parts.append(self._tag_text(child, look, anchor))
            elif _is_text(child):
                parts.append(self._string(child, look, anchor))
        return "".join(parts)

    def _tag_text(self, tag: Tag, look: Look, anchor: str) -> str:
        classes = set(tag.get("class", []))
        if classes & _NOT_TEXT or _is_links_list(tag, classes):
            return ""
        if "ltx_ERROR" in classes:
            self._errors += 1
            return " "
        look = _look(tag, look)
        if "ltx_note" in classes:
            self._notes.append((tag, look))
            return " "
        if tag.name == "math":
            return self._math(tag, look, anchor)
        if "ltx_tabular" in classes:
            return f" {self._rows(tag, look, anchor)} "
        text = self._text(tag, look, anchor)
        return f" {text} " if tag.name in _BLOCK_LEVEL else text

    def _string(self, string: NavigableString, look: Look, anchor: str) -> str:
        if not string.strip():
            return str(string)
        reasons = hidden_reasons(look)
        if reasons:
            self._hide(anchor, reasons, string)
            return " "
        if look.size < RECORDED_BELOW:
            self.small.append(SmallText(anchor, round(look.size, 3), normalize_text(string)))
        # A dollar sign in the text is written as TeX writes it, so that every
        # other "$" in a block opens or closes a formula.
        return str(string).replace("$", "\\$")

    def _math(self, math: Tag, look: Look, anchor: str) -> str:
        tex = math_to_tex(math)
        reasons = hidden_reasons(look)
        # Only a known background is compared: BeautifulSoup reads the value
        # None as "a part without a mathcolor", and nearly every formula has one.
        if (
            not reasons
            and look.background is not None
            and math.find(attrs={"mathcolor": look.background}) is not None
        ):
            reasons = ("math_color",)
        if reasons:
            self._hide(anchor, reasons, tex)
            return " "
        if look.size < RECORDED_BELOW:
            self.small.append(SmallText(anchor, round(look.size, 3), tex))
        return tex

    def _hide(self, anchor: str, reasons: tuple[str, ...], text: str) -> None:
        self.hidden.append(HiddenText(anchor, reasons, normalize_text(text)))


def _is_text(node: object) -> bool:
    """A text node of the page; comments and other markup strings are not."""
    return isinstance(node, NavigableString) and not isinstance(node, PreformattedString)


def _is_row(tag: Tag) -> bool:
    return tag.name == "tr" or "ltx_tr" in tag.get("class", [])


def _is_cell(tag: Tag) -> bool:
    return tag.name in ("td", "th") or "ltx_td" in tag.get("class", [])


def _inside_cell(row: Tag, container: Tag) -> bool:
    """Whether row belongs to a table nested in a cell of container."""
    for parent in row.parents:
        if parent is container:
            return False
        if _is_cell(parent):
            return True
    return False


def _is_links_list(tag: Tag, classes: set[str]) -> bool:
    """Whether tag is the part of a reference that lists its links, label and all."""
    if "ltx_bibblock" not in classes or tag.find(class_="ltx_bib_links") is None:
        return False
    own = [
        string
        for string in tag.find_all(string=True)
        if not any("ltx_bib_links" in parent.get("class", []) for parent in string.parents)
    ]
    return "".join(own).strip() == _LINKS_LABEL


def _name(element: Tag) -> str:
    classes = element.get("class")
    return classes[0] if classes else element.name


def _title_of(element: Tag) -> Tag | None:
    for child in element.children:
        if isinstance(child, Tag) and "ltx_title" in child.get("class", []):
            return child
    return None


def _look(element: Tag, outer: Look) -> Look:
    # A drawing paints its shapes, and which shape lies under a piece of text is
    # a matter of geometry this rule does not compute: inside a drawing the
    # background is unknown until an element there sets its own.
    if element.name == "svg":
        outer = replace(outer, background=None)
    style = element.get("style")
    return look_inside(style_properties(style), outer) if style else outer


def _look_along(element: Tag, top: Tag, outer: Look) -> Look:
    """The look at element, from the look at top and every style between."""
    chain = []
    node: Tag | None = element
    while node is not None and node is not top:
        chain.append(node)
        node = node.parent
    for node in reversed(chain):
        outer = _look(node, outer)
    return outer


def look_inside(properties: dict[str, str], outer: Look) -> Look:
    """The look inside an element, from its style and the look around it.

    A property the element does not set keeps its outer value: white text
    stays white inside a smaller span, and text inside a hidden element stays
    hidden. LaTeXML writes visibility only as "hidden", for a phantom, so no
    inner element is made visible again. Sizes multiply: a font-size share
    and every scale() shrink the text further. LaTeXML oxide writes colours
    as the variables --ltx-fg-color and --ltx-bg-color, which the page's
    stylesheet reads. An inline color or background-color is read first, as
    CSS lets an inline declaration win over an ordinary stylesheet rule; no
    reviewed page sets both.
    """
    return Look(
        color=properties.get("color", properties.get("--ltx-fg-color", outer.color)),
        background=properties.get(
            "background-color", properties.get("--ltx-bg-color", outer.background)
        ),
        visible=properties.get("visibility", "visible") == "visible" and outer.visible,
        size=outer.size
        * font_size_factor(properties.get("font-size"))
        * transform_scale(properties.get("transform")),
    )
