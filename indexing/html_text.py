"""Text from arXiv's LaTeXML HTML: formulas and inline styles."""

from bs4 import Tag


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