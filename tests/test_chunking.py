import pytest

from indexing.chunking import pack, split_sentences


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("We fix the seed. The loss drops.", ["We fix the seed.", "The loss drops."]),
        ("Is it new? Yes. It works! Then stop.", ["Is it new?", "Yes.", "It works!", "Then stop."]),
        ("The loss is 0.5. It drops.", ["The loss is 0.5.", "It drops."]),
    ],
    ids=["full-stop", "question-and-exclamation-marks", "point-inside-a-number"],
)
def test_split_sentences_cuts_at_sentence_ends(text, expected):
    assert split_sentences(text, formulas=True) == expected


@pytest.mark.parametrize(
    "text",
    [
        "A single clause without an end mark",
        "We stop here. then we go on.",
        "We report it in Sec. 4 of the paper.",
    ],
    ids=["no-end-mark", "lowercase-after", "digit-after"],
)
def test_split_sentences_keeps_text_without_a_sentence_end_whole(text):
    assert split_sentences(text, formulas=True) == [text]


@pytest.mark.parametrize(
    "text",
    [
        "We follow Smith et al. Their model works.",
        "As in Fig. A1 the loss drops.",
        "We minimise Eq. B2 here.",
        "We test models, e.g. BERT and others.",
        "We test one model, i.e. BERT alone.",
        "We compare GPT vs. Claude here.",
        "We see the same, cf. Table 2 below.",
        "This is shown (Fig. A1) in the paper.",
        "Fig. A1 shows the loss.",
    ],
    ids=["et-al", "fig", "eq", "e-g", "i-e", "vs", "cf", "after-a-parenthesis", "at-the-start"],
)
def test_split_sentences_does_not_cut_after_an_abbreviation(text):
    assert split_sentences(text, formulas=True) == [text]


def test_split_sentences_cuts_after_a_word_that_only_ends_like_an_abbreviation():
    assert split_sentences("We build it for devs. They like it.", formulas=True) == [
        "We build it for devs.",
        "They like it.",
    ]


def test_split_sentences_does_not_cut_inside_a_formula():
    assert split_sentences("We set $x. Y$ here. Then stop.", formulas=True) == [
        "We set $x. Y$ here.",
        "Then stop.",
    ]


def test_split_sentences_reads_an_escaped_dollar_sign_as_text():
    text = r"It costs \$5. Then $x. Y$ costs \$7. Done."

    assert split_sentences(text, formulas=True) == [
        r"It costs \$5.",
        r"Then $x. Y$ costs \$7.",
        "Done.",
    ]


def test_split_sentences_ends_a_formula_after_a_tex_line_break():
    text = r"We write $a \\$ here. Then stop."

    assert split_sentences(text, formulas=True) == [r"We write $a \\$ here.", "Then stop."]


def test_split_sentences_reads_every_dollar_sign_as_text_without_formulas():
    text = "It costs $5. Then it costs $7. The end."

    assert split_sentences(text, formulas=False) == [
        "It costs $5.",
        "Then it costs $7.",
        "The end.",
    ]


@pytest.mark.parametrize(
    "text",
    [
        "Is it new? Yes. We follow Smith et al. They agree (Fig. A1). See $x. Y$ now. Done!",
        r"It costs \$5. Then $x. Y$ costs \$7. Done.",
        "It costs $5. Then $x$ is set. Done.",
    ],
    ids=["mixed-rules", "escaped-dollar-signs", "odd-number-of-dollar-signs"],
)
@pytest.mark.parametrize("formulas", [True, False], ids=["formulas", "no-formulas"])
def test_split_sentences_loses_and_adds_nothing(text, formulas):
    assert " ".join(split_sentences(text, formulas=formulas)) == text


@pytest.mark.parametrize(
    ("counts", "budget", "expected"),
    [
        ([200, 250, 100, 300], 500, [(0, 2), (2, 4)]),
        ([200, 250, 100], 500, [(0, 2), (2, 3)]),
        ([100, 100], 500, [(0, 2)]),
        ([250, 250, 1], 500, [(0, 2), (2, 3)]),
        ([200, 200, 1], 400, [(0, 2), (2, 3)]),
        ([250, 250, 250, 250], 500, [(0, 2), (2, 4)]),
        ([300, 300, 300], 500, [(0, 1), (1, 2), (2, 3)]),
        ([500, 100], 500, [(0, 1), (1, 2)]),
        ([], 500, []),
    ],
    ids=[
        "over-in-the-middle",
        "over-at-the-end",
        "never-over",
        "exactly-full",
        "exactly-full-under-another-budget",
        "exactly-full-twice",
        "moved-piece-overflows-again",
        "one-piece-exactly-full",
        "empty",
    ],
)
def test_pack_fills_each_range_up_to_the_budget(counts, budget, expected):
    assert pack(counts, budget) == expected


@pytest.mark.parametrize(
    "counts",
    [[600], [100, 600]],
    ids=["first-piece", "after-other-pieces"],
)
def test_pack_rejects_a_piece_over_the_budget(counts):
    with pytest.raises(ValueError):
        pack(counts, 500)
