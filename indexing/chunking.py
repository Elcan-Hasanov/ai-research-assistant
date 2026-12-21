"""Chunking: cutting block text at sentence ends and packing pieces into chunks."""

ABBREVIATIONS = ("et al.", "Fig.", "Eq.", "e.g.", "i.e.", "vs.", "cf.")


def split_sentences(text: str, *, formulas: bool) -> list[str]:
    """Split text at sentence ends, losing and adding nothing.

    A cut is a space after ".", "?" or "!" that comes before an uppercase
    letter, follows none of ABBREVIATIONS and is not inside a formula.
    With formulas=True the text is read as TeX reads it: "$" opens or closes
    a formula and "\\$" is a dollar sign, as the HTML extraction and arXiv's
    abstracts write them. PDF text has no formulas, so there every "$" is an
    ordinary character. For every text,
    " ".join(split_sentences(text, formulas=...)) == text.
    """
    sentences = []
    start = 0
    inside_formula = False
    for i, char in enumerate(text):
        if char == "$" and formulas and not _is_escaped(text, i):
            inside_formula = not inside_formula
        elif (
            char == " "
            and not inside_formula
            and i > 0
            and text[i - 1] in ".?!"
            and text[i + 1 : i + 2].isupper()
            and not _follows_abbreviation(text, i)
        ):
            sentences.append(text[start:i])
            start = i + 1
    sentences.append(text[start:])
    return sentences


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


def pack(counts: list[int], budget: int) -> list[tuple[int, int]]:
    """Group consecutive token counts into ranges that stay within the budget.

    Each range is (start, end), the pieces counts[start:end], and the ranges
    cover every piece in order. A range is filled greedily: it closes only
    when the next piece would take its total over the budget. A piece over
    the budget raises ValueError, as no range could hold it.
    """
    start = 0
    total = 0
    result = []

    for index, count in enumerate(counts):
        if count > budget:
            raise ValueError(f"piece {index} has {count} tokens, over the budget of {budget}")
        if total + count > budget:
            result.append((start, index))
            start = index
            total = 0
        total += count

    if start < len(counts):
        result.append((start, len(counts)))

    return result
