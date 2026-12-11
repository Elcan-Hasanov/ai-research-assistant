import pytest

from indexing.hidden_text import HIDDEN_BELOW, Look, hidden_reasons


@pytest.mark.parametrize(
    ("look", "expected"),
    [
        (Look(color="#FFFFFF", visible=False, size=0.05), ("color", "visibility", "size")),
        (Look(size=HIDDEN_BELOW), ()),
    ],
    ids=["every-reason-at-once", "at-the-size-threshold"],
)
def test_hidden_reasons_names_every_reason_the_reader_cannot_see_text(look, expected):
    assert hidden_reasons(look) == expected
