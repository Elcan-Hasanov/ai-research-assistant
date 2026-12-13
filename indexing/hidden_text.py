"""When the reader cannot see a piece of text, for every extraction format."""

from dataclasses import dataclass

# Sizes are shares of the normal text size. LaTeX's smallest standard size,
# \tiny, is 0.5 and readable. Text below HIDDEN_BELOW is hidden; kept text
# below RECORDED_BELOW is recorded for the extraction measurement. LaTeXML
# rounds every percentage, so a nested \tiny can come out just under 0.5
# (0.71 x 0.70 = 0.497); RECORDED_BELOW sits under that.
HIDDEN_BELOW = 0.10
RECORDED_BELOW = 0.49


@dataclass(frozen=True)
class Look:
    """How text at one point of the page is drawn.

    The defaults are the page itself: black text on white, visible, at the
    normal size. size is a share of the normal text size. background is None
    where it is unknown: inside a drawing, where shapes paint it rather than
    styles.
    """

    color: str = "#000000"
    background: str | None = "#FFFFFF"
    visible: bool = True
    size: float = 1.0


def hidden_reasons(look: Look) -> tuple[str, ...]:
    """Why a reader cannot see text drawn with this look; empty if they can.

    "color": the text has the background's color, when the background is
    known. "visibility": it is not drawn, as inside a hidden HTML element or
    in PDF's invisible text mode. "size": it is below HIDDEN_BELOW of the
    normal size.
    """
    reasons = ()
    if look.background is not None and look.color == look.background:
        reasons += ("color",)
    if not look.visible:
        reasons += ("visibility",)
    if look.size < HIDDEN_BELOW:
        reasons += ("size",)
    return reasons
