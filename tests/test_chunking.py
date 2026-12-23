import hashlib

import pytest

from indexing.chunking import chunk_article, pack, split_sentences, split_words
from indexing.extracted_text import Block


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
@pytest.mark.parametrize("split", [split_sentences, split_words])
def test_splitting_loses_and_adds_nothing(split, text, formulas):
    assert " ".join(split(text, formulas=formulas)) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("$a + b$ is the loss", ["$a + b$", "is", "the", "loss"]),
        ("The loss $a + b$ drops", ["The", "loss", "$a + b$", "drops"]),
        ("The loss is $a + b$", ["The", "loss", "is", "$a + b$"]),
        (r"It costs \$5 or \$7", ["It", "costs", r"\$5", "or", r"\$7"]),
    ],
    ids=["formula-first", "formula-in-the-middle", "formula-last", "escaped-dollar-signs"],
)
def test_split_words_keeps_a_formula_as_one_word(text, expected):
    assert split_words(text, formulas=True) == expected


def test_split_words_reads_every_dollar_sign_as_text_without_formulas():
    assert split_words("It costs $5 or $7", formulas=False) == ["It", "costs", "$5", "or", "$7"]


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


# --- chunk_article -----------------------------------------------------------
# The tests count tokens as words: one per word of the text, plus [CLS] and
# [SEP]. Like the model's tokenizer, the count of texts joined by whitespace
# is then the sum of their counts minus 2. With the title "T" and the
# section "1 Intro" the header counts 5 tokens, so in a window of 20 the
# text of a chunk has 15.


def _count(text):
    return len(text.split()) + 2


def _block(order, text, kind="paragraph", path=("1 Intro",), anchor=None):
    if anchor is None:
        anchor = f"S1.p{order}"
    return Block(kind=kind, section_path=path, anchor=anchor, order=order, text=text)


def _chunks(blocks, source="html", title="T", abstract="An API abstract.", count=_count):
    return chunk_article(
        arxiv_id="2608.00001",
        version=2,
        title=title,
        abstract=abstract,
        source=source,
        blocks=blocks,
        count_tokens=count,
        max_tokens=20,
    )


def _words(prefix, number):
    return " ".join(f"{prefix}{i}" for i in range(number))


def test_chunk_article_takes_every_kind_but_references_and_front_matter():
    kinds = [
        ("front_matter", ()),
        ("abstract", ()),
        ("paragraph", ("1 Intro",)),
        ("footnote", ("1 Intro",)),
        ("figure_caption", ("1 Intro",)),
        ("table", ("1 Intro",)),
        ("algorithm", ("1 Intro",)),
        ("reference", ("References",)),
    ]
    blocks = [_block(i, kind, kind=kind, path=path) for i, (kind, path) in enumerate(kinds)]

    texts = [chunk.text for chunk in _chunks(blocks)]

    assert texts == ["abstract", "paragraph footnote figure_caption table algorithm"]


def test_chunk_article_packs_the_blocks_of_a_section_up_to_the_budget():
    blocks = [_block(1, _words("a", 6)), _block(2, _words("b", 6)), _block(3, _words("c", 6))]

    chunks = _chunks(blocks)

    assert [chunk.text for chunk in chunks] == [
        f"{_words('a', 6)} {_words('b', 6)}",
        _words("c", 6),
    ]
    assert [(chunk.first_block, chunk.last_block) for chunk in chunks] == [(1, 2), (3, 3)]


def test_chunk_article_starts_a_new_chunk_at_every_section():
    blocks = [_block(1, "one two", path=("1 Intro",)), _block(2, "three four", path=("2 Method",))]

    assert [chunk.text for chunk in _chunks(blocks)] == ["one two", "three four"]


def test_chunk_article_keeps_every_pdf_page_apart():
    blocks = [
        _block(1, "first page", kind="page", path=(), anchor="page=1"),
        _block(2, "second page", kind="page", path=(), anchor="page=2"),
    ]

    chunks = _chunks(blocks, source="pdf")

    assert [chunk.text for chunk in chunks] == ["first page", "second page"]
    assert [chunk.anchors for chunk in chunks] == [("page=1",), ("page=2",)]


def test_chunk_article_keeps_the_abstract_apart_from_text_outside_any_section():
    blocks = [
        _block(1, "The abstract.", kind="abstract", path=(), anchor=""),
        _block(2, "A teaser figure.", kind="figure_caption", path=(), anchor="S0.F1"),
    ]

    assert [chunk.text for chunk in _chunks(blocks)] == ["The abstract.", "A teaser figure."]


def test_chunk_article_carries_the_section_path_of_its_blocks():
    blocks = [
        _block(1, "Short.", path=("2 Method", "2.1 Data")),
        _block(2, _words("w", 20), path=("3 Results",)),
    ]

    paths = [chunk.section_path for chunk in _chunks(blocks)]

    assert paths == [("2 Method", "2.1 Data"), ("3 Results",), ("3 Results",)]


def test_chunk_article_keeps_a_block_of_exactly_the_budget_whole():
    text = _words("w", 15)

    (chunk,) = _chunks([_block(1, text)])

    assert (chunk.text, chunk.span) == (text, None)


def test_chunk_article_keeps_a_sentence_of_exactly_the_budget_whole():
    sentences = [
        "We start here.",
        "Every step then moves all the weights of the network a little along the gradient.",
        "Then it stops.",
    ]

    chunks = _chunks([_block(1, " ".join(sentences))])

    assert [chunk.text for chunk in chunks] == sentences


def test_chunk_article_writes_the_header_into_the_embedding_text_only():
    blocks = [
        _block(1, "Inside a section.", path=("2 Method", "2.1 Data")),
        _block(2, "The abstract.", kind="abstract", path=(), anchor=""),
    ]

    chunks = _chunks(blocks, title="A  title\nover two lines")

    assert [(chunk.text, chunk.embedding_text) for chunk in chunks] == [
        ("Inside a section.", "A title over two lines\n\n2 Method > 2.1 Data\n\nInside a section."),
        ("The abstract.", "A title over two lines\n\nThe abstract."),
    ]


def test_chunk_article_cuts_a_block_over_the_budget_into_even_parts_at_sentence_ends():
    # 5 + 5 + 5 + 1 = 16 words over a budget of 15. Packing greedily would
    # leave the last sentence alone; even parts take two sentences each.
    text = "Aa bb cc dd ee. Ff gg hh ii jj. Kk ll mm nn oo. Done."
    block = _block(1, text)

    chunks = _chunks([block])

    texts = [chunk.text for chunk in chunks]
    assert texts == ["Aa bb cc dd ee. Ff gg hh ii jj.", "Kk ll mm nn oo. Done."]
    assert [text[chunk.span[0] : chunk.span[1]] for chunk in chunks] == texts


def test_chunk_article_cuts_a_table_between_rows():
    text = "a1 | b1 | c1 ; a2 | b2 | c2 ; a3 | b3 | c3 ; a4 | b4 | c4"

    chunks = _chunks([_block(1, text, kind="table", anchor="S1.T1")])

    assert [chunk.text for chunk in chunks] == [
        "a1 | b1 | c1 ; a2 | b2 | c2 ;",
        "a3 | b3 | c3 ; a4 | b4 | c4",
    ]


def test_chunk_article_cuts_a_sentence_over_the_budget_between_words():
    words = [f"w{i}" for i in range(20)]

    chunks = _chunks([_block(1, " ".join(words))])

    assert [chunk.text for chunk in chunks] == [" ".join(words[:10]), " ".join(words[10:])]


def test_chunk_article_leaves_a_formula_that_fits_whole_between_words():
    # 21 words: the evenest cut would fall after the 11th, "$w".
    text = "We move every weight of the network by one step $w - r * g$ at the end of each epoch"

    chunks = _chunks([_block(1, text)])

    assert [chunk.text for chunk in chunks] == [
        "We move every weight of the network by one step",
        "$w - r * g$ at the end of each epoch",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Here $y = a + b + c + d + e + f + g$ holds",
            ["Here", "$y = a + b + c + d + e + f + g$", "holds"],
        ),
        (
            "Here $2 y = a + b + c + d + e + f + g$ holds",
            ["Here $2 y = a + b + c", "+ d + e + f + g$ holds"],
        ),
    ],
    ids=["exactly-the-budget", "one-token-over"],
)
def test_chunk_article_cuts_inside_a_formula_only_when_it_is_over_the_budget(text, expected):
    assert [chunk.text for chunk in _chunks([_block(1, text)])] == expected


def test_chunk_article_cuts_between_words_after_an_unpaired_dollar_sign():
    words = ["It", "costs", "$5", *(f"w{i}" for i in range(17))]

    chunks = _chunks([_block(1, " ".join(words))])

    assert [chunk.text for chunk in chunks] == [" ".join(words[:10]), " ".join(words[10:])]


def test_chunk_article_cuts_a_pdf_page_between_words_whatever_its_dollar_signs():
    # The even cut, after the 10th word, falls between the two dollar signs.
    text = "We paid $5 for every hour of the first run and then only $7 for all the later ones"

    chunks = _chunks([_block(1, text, kind="page", path=())], source="pdf")

    assert [chunk.text for chunk in chunks] == [
        "We paid $5 for every hour of the first run",
        "and then only $7 for all the later ones",
    ]


def test_chunk_article_rejects_a_word_over_the_budget():
    def count_characters(text):
        return len("".join(text.split())) + 2

    with pytest.raises(ValueError, match="block 1 at #S1.p1"):
        _chunks([_block(1, "x" * 30, path=())], count=count_characters)


def test_chunk_article_rejects_a_header_that_fills_the_window():
    with pytest.raises(ValueError):
        _chunks([_block(1, "Some text.")], title=_words("t", 20))


def test_chunk_article_rejects_token_counts_that_do_not_add_up():
    def count_with_line_breaks(text):
        return len(text.split()) + 2 + 5 * text.count("\n\n")

    with pytest.raises(ValueError):
        _chunks([_block(1, _words("a", 9))], count=count_with_line_breaks)


def test_chunk_article_keeps_every_embedding_text_within_the_window():
    blocks = [
        _block(1, _words("a", 14)),
        _block(2, _words("b", 15)),
        _block(3, "Aa bb cc dd ee ff. Gg hh ii jj kk ll. Mm nn oo pp qq rr."),
        _block(4, _words("c", 40), path=("2 Method",)),
    ]

    chunks = _chunks(blocks)

    assert all(chunk.tokens == _count(chunk.embedding_text) <= 20 for chunk in chunks)


def test_chunk_article_loses_and_adds_no_text():
    blocks = [
        _block(1, "Front.", kind="front_matter", path=()),
        _block(2, "Abstract text here.", kind="abstract", path=(), anchor=""),
        _block(3, _words("a", 12)),
        _block(4, "Aa bb cc dd ee. Ff gg hh ii jj. Kk ll mm nn oo. Done."),
        _block(5, "x1 | y1 ; x2 | y2 ; x3 | y3 ; x4 | y4 ; x5 | y5", kind="table", anchor="S1.T1"),
        _block(6, _words("m", 30), path=("2 Method",)),
        _block(7, "A ref.", kind="reference", path=("References",)),
    ]
    taken = [block for block in blocks if block.kind not in ("front_matter", "reference")]

    chunks = _chunks(blocks)

    assert " ".join(chunk.text for chunk in chunks) == " ".join(block.text for block in taken)


def test_chunk_article_numbers_chunks_and_hashes_their_embedding_text():
    chunks = _chunks([_block(1, "one"), _block(2, "two", path=("2 Method",))])

    assert [(chunk.arxiv_id, chunk.version, chunk.ordinal) for chunk in chunks] == [
        ("2608.00001", 2, 0),
        ("2608.00001", 2, 1),
    ]
    assert [chunk.content_hash for chunk in chunks] == [
        hashlib.sha256(chunk.embedding_text.encode("utf-8")).hexdigest() for chunk in chunks
    ]


def test_chunk_article_changes_every_hash_when_the_title_changes():
    blocks = [_block(1, "one"), _block(2, "two", path=("2 Method",))]

    before = [chunk.content_hash for chunk in _chunks(blocks, title="T")]
    after = [chunk.content_hash for chunk in _chunks(blocks, title="U")]

    assert all(old != new for old, new in zip(before, after, strict=True))


def test_chunk_article_carries_the_anchors_and_orders_of_its_blocks():
    blocks = [
        _block(4, "A paragraph.", anchor="S1.p1"),
        _block(5, "Its footnote.", kind="footnote", anchor="S1.p1"),
        _block(6, "Next paragraph.", anchor="S1.p2"),
    ]

    (chunk,) = _chunks(blocks)

    assert (chunk.anchors, chunk.first_block, chunk.last_block, chunk.span) == (
        ("S1.p1", "S1.p2"),
        4,
        6,
        None,
    )


def test_chunk_article_makes_a_version_without_text_from_title_and_abstract():
    (chunk,) = _chunks([], source=None, abstract="An  abstract\nover two lines.")

    assert (chunk.source, chunk.text, chunk.embedding_text) == (
        "abstract",
        "An abstract over two lines.",
        "T\n\nAn abstract over two lines.",
    )
    assert (chunk.anchors, chunk.first_block, chunk.last_block, chunk.span) == (
        (),
        None,
        None,
        None,
    )


def test_chunk_article_cuts_an_abstract_over_the_budget():
    abstract = "Aa bb cc dd ee ff gg hh ii. Jj kk ll mm nn oo pp qq rr ss."

    chunks = _chunks([], source=None, abstract=abstract)

    texts = [chunk.text for chunk in chunks]
    assert texts == ["Aa bb cc dd ee ff gg hh ii.", "Jj kk ll mm nn oo pp qq rr ss."]
    assert [abstract[chunk.span[0] : chunk.span[1]] for chunk in chunks] == texts


@pytest.mark.parametrize("abstract", [None, "", " \n "], ids=["none", "empty", "blank"])
def test_chunk_article_gives_no_chunks_to_a_version_without_text_or_abstract(abstract):
    assert _chunks([], source=None, abstract=abstract) == []


def test_chunk_article_leaves_the_api_abstract_out_when_the_version_has_text():
    texts = [chunk.text for chunk in _chunks([_block(1, "Body.")], abstract="The API abstract.")]

    assert texts == ["Body."]


@pytest.mark.parametrize(
    ("source", "kind", "expected"),
    [
        ("pdf", "page", ["Aa bb cc $5. Dd ee ff gg hh.", "Ii jj kk $7. Ll mm nn oo pp."]),
        ("html", "paragraph", ["Aa bb cc $5. Dd ee ff gg hh. Ii jj kk $7.", "Ll mm nn oo pp."]),
    ],
    ids=["pdf-has-no-formulas", "html-reads-a-pair-as-a-formula"],
)
def test_chunk_article_reads_dollar_signs_as_its_source_writes_them(source, kind, expected):
    # Without a section path the header is the title alone, so the budget is 17.
    text = "Aa bb cc $5. Dd ee ff gg hh. Ii jj kk $7. Ll mm nn oo pp."

    chunks = _chunks([_block(1, text, kind=kind, path=())], source=source)

    assert [chunk.text for chunk in chunks] == expected
