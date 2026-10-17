"""Deterministic token estimator (no BPE download, works offline).

Short words count as one token, long words as one token per ~5 characters, and each
punctuation mark as one token. On English prose this lands within a few percent of
OpenAI's cl100k encoding, which is all chunk sizing and context budgets need.
"""

import re

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def _cost(piece: str) -> int:
    if not piece[0].isalnum() and piece[0] != "_":
        return 1
    n = len(piece)
    return 1 if n <= 8 else -(-n // 5)


def count_tokens(text: str) -> int:
    return sum(_cost(m.group()) for m in _TOKEN_RE.finditer(text))


def token_boundaries(text: str) -> list[tuple[int, int, int]]:
    """(start, end, cost) for every token-ish piece, in order."""
    return [(m.start(), m.end(), _cost(m.group())) for m in _TOKEN_RE.finditer(text)]


def truncate_to_tokens(text: str, max_tokens: int) -> str:
    total = 0
    for start, _end, cost in token_boundaries(text):
        if total + cost > max_tokens:
            return text[:start].rstrip()
        total += cost
    return text
