import pytest

from indexing.extracted_text import normalize_text


def test_normalize_text_composes_characters_to_nfc():
    assert normalize_text("e\u0301") == "\u00e9"


def test_normalize_text_keeps_compatibility_characters():
    assert normalize_text("x²") == "x²"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hello\n\n\tWorld", "Hello World"),
        ("Hello\xa0World", "Hello World"),
        (" \n\t Hello   World \t\n ", "Hello World"),
    ],
    ids=["newline-and-tab-inside", "no-break-space", "mixed-runs-and-edges"],
)
def test_normalize_text_collapses_whitespace_to_single_spaces(text, expected):
    assert normalize_text(text) == expected