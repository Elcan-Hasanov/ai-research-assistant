import pytest
from bs4 import BeautifulSoup

from indexing.html_text import math_to_tex, style_properties


def _math(html: str):
    return BeautifulSoup(html, "lxml").find("math")


def test_math_to_tex_writes_the_alttext_once_between_dollar_signs():
    math = _math(
        '<math alttext="O(n\\log n)"><semantics><mrow><mi>O</mi><mo>&#8203;</mo>'
        "<mrow><mo>(</mo><mi>n</mi><mo>&#8289;</mo><mi>log</mi><mi>n</mi><mo>)</mo></mrow>"
        '</mrow><annotation encoding="application/x-tex">O(n\\log n)</annotation>'
        "</semantics></math>"
    )

    assert math_to_tex(math) == "$O(n\\log n)$"


@pytest.mark.parametrize(
    ("alttext", "expected"),
    [
        ("x+\\lambda%\n\\lVert\\theta\\rVert", "$x+\\lambda\\lVert\\theta\\rVert$"),
        ("\\alpha%\n+\\beta%\n+\\gamma", "$\\alpha+\\beta+\\gamma$"),
        ("50\\%%\ny", "$50\\%y$"),
        ("\\alpha\nx", "$\\alpha\nx$"),
    ],
    ids=[
        "latexml-break-removed",
        "every-latexml-break-removed",
        "literal-percent-kept",
        "space-newline-kept",
    ],
)
def test_math_to_tex_removes_only_latexml_line_breaks(alttext, expected):
    math = _math(f'<math alttext="{alttext}"></math>')

    assert math_to_tex(math) == expected


def test_math_to_tex_raises_when_alttext_is_missing():
    math = _math("<math><mi>x</mi></math>")

    with pytest.raises(KeyError):
        math_to_tex(math)


@pytest.mark.parametrize(
    ("style", "expected"),
    [
        (
            "color:#FFFFFF;background-color:#FFFF00;",
            {"color": "#FFFFFF", "background-color": "#FFFF00"},
        ),
        ("visibility:hidden", {"visibility": "hidden"}),
        (
            "transform:translate(-22.7pt,3.3pt) scale(0.05,0.05) ;",
            {"transform": "translate(-22.7pt,3.3pt) scale(0.05,0.05)"},
        ),
    ],
    ids=["two-declarations", "no-final-semicolon", "space-before-semicolon"],
)
def test_style_properties_reads_latexml_styles(style, expected):
    assert style_properties(style) == expected