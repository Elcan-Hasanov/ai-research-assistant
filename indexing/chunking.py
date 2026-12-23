"""Chunking: cutting an article version's text into the units retrieval searches.

chunk_article is the stage: it takes the blocks extract_article_text gives,
or the API abstract when a version has no text, and returns the chunks with
where each came from. The functions below it are its parts.
"""

import hashlib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from itertools import accumulate, groupby, pairwise

from indexing.extracted_text import Block, normalize_text

ABBREVIATIONS = ("et al.", "Fig.", "Eq.", "e.g.", "i.e.", "vs.", "cf.")
# The kinds chunks are made of; references and front matter are left out.
INCLUDED_KINDS = frozenset(
    {"abstract", "paragraph", "footnote", "figure_caption", "table", "algorithm", "page"}
)
# Kinds whose text is rows joined by " ; ": they are cut between rows.
ROW_KINDS = frozenset({"table", "algorithm"})
# count_tokens counts [CLS] and [SEP] once in every text, so the count of
# texts joined by whitespace is the sum of their counts minus this.
SPECIAL_TOKENS = 2


@dataclass(frozen=True)
class Chunk:
    """One unit retrieval searches, and where in the article it came from.

    text is what is stored and shown. embedding_text is the header (the
    title, and the section path when there is one) and the text: the
    model's input, which counts tokens. first_block and last_block are the
    orders of the first and last block the text comes from and anchors their
    anchors; span is set when the chunk is a part of one block, so that
    block.text[start:end] == text. A version without text gets chunks from
    the API abstract: source "abstract", no blocks, and a span, if any, into
    the normalised abstract.
    """

    arxiv_id: str
    version: int
    ordinal: int
    source: str
    section_path: tuple[str, ...]
    anchors: tuple[str, ...]
    first_block: int | None
    last_block: int | None
    span: tuple[int, int] | None
    text: str
    embedding_text: str
    tokens: int
    content_hash: str


@dataclass(frozen=True)
class _Draft:
    """A chunk before its number and counts: header, place and text."""

    header: str
    section_path: tuple[str, ...]
    blocks: tuple[Block, ...]
    span: tuple[int, int] | None
    text: str


def chunk_article(
    *,
    arxiv_id: str,
    version: int,
    title: str,
    abstract: str | None,
    source: str | None,
    blocks: Sequence[Block],
    count_tokens: Callable[[str], int],
    max_tokens: int,
) -> list[Chunk]:
    """The chunks of one article version, in reading order.

    source and blocks are what extract_article_text gave. With a source the
    chunks are cut from the blocks and the API abstract is not used; without
    one they come from the title and the API abstract, and a version with
    neither gets none. Every embedding_text counts at most max_tokens.
    ValueError means a broken assumption: a word or a header too long for
    the window, or token counts that do not add up.
    """
    if source is None:
        drafts = _abstract_drafts(title, abstract, count_tokens, max_tokens)
        chunk_source = "abstract"
    else:
        drafts = _block_drafts(title, source, blocks, count_tokens, max_tokens)
        chunk_source = source
    return [
        _chunk(arxiv_id, version, ordinal, chunk_source, draft, count_tokens, max_tokens)
        for ordinal, draft in enumerate(drafts)
    ]


def _block_drafts(
    title: str,
    source: str,
    blocks: Sequence[Block],
    count_tokens: Callable[[str], int],
    max_tokens: int,
) -> Iterator[_Draft]:
    included = [block for block in blocks if block.kind in INCLUDED_KINDS]
    formulas = source != "pdf"
    for _, section in groupby(included, key=_section_key(source)):
        section = list(section)
        header = _header(title, section[0].section_path)
        budget = _budget(header, count_tokens, max_tokens)
        yield from _section_drafts(header, section, budget, count_tokens, formulas)


def _section_key(source: str) -> Callable[[Block], object]:
    """A chunk never crosses a page of a PDF or a section of an HTML page.

    The abstract is a section of its own, though its path is empty.
    """
    if source == "pdf":
        return lambda block: block.order
    return lambda block: (block.kind == "abstract", block.section_path)


def _header(title: str, section_path: tuple[str, ...]) -> str:
    """The title, and below it the section path when there is one."""
    parts = [normalize_text(title)]
    if section_path:
        parts.append(" > ".join(section_path))
    return "\n\n".join(parts)


def _budget(header: str, count_tokens: Callable[[str], int], max_tokens: int) -> int:
    """The tokens left in the window for text once the header is in it."""
    budget = max_tokens - count_tokens(header)
    if budget <= 0:
        raise ValueError(f"the header alone fills the window of {max_tokens} tokens")
    return budget


def _section_drafts(
    header: str,
    section: list[Block],
    budget: int,
    count_tokens: Callable[[str], int],
    formulas: bool,
) -> Iterator[_Draft]:
    """Blocks that fit are packed up to the budget; a block over it is cut alone."""
    fitting: list[tuple[Block, int]] = []
    for block in section:
        block_tokens = count_tokens(block.text) - SPECIAL_TOKENS
        if block_tokens <= budget:
            fitting.append((block, block_tokens))
            continue
        yield from _packed(header, fitting, budget)
        fitting = []
        try:
            parts = list(_parts(block.text, block.kind, budget, count_tokens, formulas))
        except ValueError as error:
            raise ValueError(f"block {block.order} at #{block.anchor}: {error}") from error
        for span, text in parts:
            yield _Draft(header, block.section_path, (block,), span, text)
    yield from _packed(header, fitting, budget)


def _packed(header: str, fitting: list[tuple[Block, int]], budget: int) -> Iterator[_Draft]:
    """Whole consecutive blocks, packed greedily up to the budget."""
    for start, end in pack([tokens for _, tokens in fitting], budget):
        blocks = tuple(block for block, _ in fitting[start:end])
        text = " ".join(block.text for block in blocks)
        yield _Draft(header, blocks[0].section_path, blocks, None, text)


def _parts(
    text: str,
    kind: str,
    budget: int,
    count_tokens: Callable[[str], int],
    formulas: bool,
) -> Iterator[tuple[tuple[int, int], str]]:
    """The parts of a text over the budget, with where each starts and ends."""
    pieces = _pieces(text, kind, budget, count_tokens, formulas)
    # positions[i] is where piece i starts in the text.
    positions = list(accumulate((len(piece) + 1 for piece, _ in pieces), initial=0))
    for start, end in _even_ranges([tokens for _, tokens in pieces], budget):
        span = (positions[start], positions[end] - 1)
        yield span, text[span[0] : span[1]]


def _pieces(
    text: str,
    kind: str,
    budget: int,
    count_tokens: Callable[[str], int],
    formulas: bool,
) -> list[tuple[str, int]]:
    """Sentences, or rows of a table or algorithm; the words of a piece still over the budget.

    A formula is one word, and only a formula over the budget by itself is
    split at its own spaces: pack takes no piece over the budget. Every cut
    is a single space, so " ".join of the pieces is the text.
    """
    if kind in ROW_KINDS:
        sentences_or_rows = _rows(text)
    else:
        sentences_or_rows = split_sentences(text, formulas=formulas)
    pieces = []
    for piece in sentences_or_rows:
        piece_tokens = count_tokens(piece) - SPECIAL_TOKENS
        if piece_tokens <= budget:
            pieces.append((piece, piece_tokens))
            continue
        for word in split_words(piece, formulas=formulas):
            word_tokens = count_tokens(word) - SPECIAL_TOKENS
            if word_tokens <= budget:
                pieces.append((word, word_tokens))
            else:
                pieces.extend(
                    (fragment, count_tokens(fragment) - SPECIAL_TOKENS)
                    for fragment in word.split(" ")
                )
    return pieces


def _rows(text: str) -> list[str]:
    """The rows of a table or the lines of an algorithm, each with its " ;"."""
    rows = text.split(" ; ")
    return [row + " ;" for row in rows[:-1]] + [rows[-1]]


def _even_ranges(token_counts: list[int], budget: int) -> list[tuple[int, int]]:
    """As few ranges as pack makes within the budget, the largest as small as it can be.

    A smaller budget never gives pack fewer ranges, so the smallest budget
    that still gives that many is found by halving the gap.
    """
    fewest = len(pack(token_counts, budget))
    low, high = max(token_counts), budget
    while low < high:
        middle = (low + high) // 2
        if len(pack(token_counts, middle)) <= fewest:
            high = middle
        else:
            low = middle + 1
    return pack(token_counts, low)


def _abstract_drafts(
    title: str,
    abstract: str | None,
    count_tokens: Callable[[str], int],
    max_tokens: int,
) -> list[_Draft]:
    """A version without text: chunks of the title and the API abstract."""
    text = normalize_text(abstract or "")
    if not text:
        return []
    header = normalize_text(title)
    budget = _budget(header, count_tokens, max_tokens)
    if count_tokens(text) - SPECIAL_TOKENS <= budget:
        return [_Draft(header, (), (), None, text)]
    parts = _parts(text, "abstract", budget, count_tokens, formulas=True)
    return [_Draft(header, (), (), span, part) for span, part in parts]


def _chunk(
    arxiv_id: str,
    version: int,
    ordinal: int,
    source: str,
    draft: _Draft,
    count_tokens: Callable[[str], int],
    max_tokens: int,
) -> Chunk:
    embedding_text = f"{draft.header}\n\n{draft.text}"
    tokens = count_tokens(embedding_text)
    if tokens > max_tokens:
        raise ValueError(f"chunk {ordinal} counts {tokens} tokens, over the window of {max_tokens}")
    return Chunk(
        arxiv_id=arxiv_id,
        version=version,
        ordinal=ordinal,
        source=source,
        section_path=draft.section_path,
        anchors=tuple(dict.fromkeys(block.anchor for block in draft.blocks if block.anchor)),
        first_block=draft.blocks[0].order if draft.blocks else None,
        last_block=draft.blocks[-1].order if draft.blocks else None,
        span=draft.span,
        text=draft.text,
        embedding_text=embedding_text,
        tokens=tokens,
        content_hash=hashlib.sha256(embedding_text.encode("utf-8")).hexdigest(),
    )


def split_sentences(text: str, *, formulas: bool) -> list[str]:
    """Split text at sentence ends, losing and adding nothing.

    A cut is a space after ".", "?" or "!" that comes before an uppercase
    letter, follows none of ABBREVIATIONS and is not inside a formula:
    sentences are built from split_words, where a formula is one word. For
    every text, " ".join(split_sentences(text, formulas=...)) == text.
    """
    sentences = []
    start = 0
    space = -1  # the position of the space after the word
    for word, following in pairwise(split_words(text, formulas=formulas)):
        space += len(word) + 1
        if (
            word.endswith((".", "?", "!"))
            and following[:1].isupper()
            and not _follows_abbreviation(text, space)
        ):
            sentences.append(text[start:space])
            start = space + 1
    sentences.append(text[start:])
    return sentences


def split_words(text: str, *, formulas: bool) -> list[str]:
    """Split text at its spaces, a formula counting as one word.

    With formulas=True the text is read as TeX reads it: "$" opens or closes
    a formula and "\\$" is a dollar sign, as the HTML extraction and arXiv's
    abstracts write them. An unpaired "$" makes the rest of the text one
    word. PDF text has no formulas, so there every "$" is an ordinary
    character. For every text, " ".join(split_words(text, formulas=...)) == text.
    """
    words = []
    start = 0
    inside_formula = False
    for i, char in enumerate(text):
        if char == "$" and formulas and not _is_escaped(text, i):
            inside_formula = not inside_formula
        elif char == " " and not inside_formula:
            words.append(text[start:i])
            start = i + 1
    words.append(text[start:])
    return words


def _is_escaped(text: str, position: int) -> bool:
    """Whether an odd number of backslashes stands right before the position.

    TeX reads "\\$" as a dollar sign and "\\\\$" as a line break before a
    formula's "$", so only an odd run of backslashes escapes.
    """
    backslashes = 0
    while backslashes < position and text[position - backslashes - 1] == "\\":
        backslashes += 1
    return backslashes % 2 == 1


def _follows_abbreviation(text: str, space: int) -> bool:
    """Whether the text before the space ends with an abbreviation as a whole word."""
    for abbreviation in ABBREVIATIONS:
        begin = space - len(abbreviation)
        if text.endswith(abbreviation, 0, space) and (begin == 0 or text[begin - 1] in " ("):
            return True
    return False


def pack(token_counts: list[int], budget: int) -> list[tuple[int, int]]:
    """Group consecutive token counts into ranges that stay within the budget.

    Each range is (start, end), the pieces token_counts[start:end], and the
    ranges cover every piece in order. A range is filled greedily: it closes
    only when the next piece would take its total over the budget. A piece
    over the budget raises ValueError, as no range could hold it.
    """
    start = 0
    total = 0
    result = []

    for index, tokens in enumerate(token_counts):
        if tokens > budget:
            raise ValueError(f"piece {index} has {tokens} tokens, over the budget of {budget}")
        if total + tokens > budget:
            result.append((start, index))
            start = index
            total = 0
        total += tokens

    if start < len(token_counts):
        result.append((start, len(token_counts)))

    return result
