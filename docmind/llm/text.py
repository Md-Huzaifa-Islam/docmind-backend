"""Small, deterministic text utilities shared by the mock providers and the eval metrics."""

import re

STOPWORDS = frozenset(
    """
    a about above after again all also am an and any are as at be because been before being
    below between both but by can could did do does doing down during each few for from
    further had has have having he her here hers him his how i if in into is it its itself
    just me more most my no nor not now of off on once only or other our ours out over own
    same she should so some such than that the their theirs them then there these they this
    those through to too under until up very was we were what when where which while who
    whom why will with would you your yours yourself please tell know get got want need i'm
    can't don't
    often many much happen happens happened take takes taken
    """.split()  # noqa: SIM905
)

_WORD = re.compile(r"[a-z0-9]+(?:['’][a-z]+)?")


def stem(word: str) -> str:
    """A tiny suffix stripper: enough to match refund/refunds/refunded, plan/plans."""
    for suffix in ("ations", "ation", "ments", "ment", "ings", "ing", "ies", "ied", "ed", "es", "ly", "s"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            base = word[: -len(suffix)]
            if suffix in ("ies", "ied"):
                return base + "y"
            return base
    return word


def words(text: str) -> list[str]:
    return _WORD.findall(text.lower().replace("’", "'"))


def content_terms(text: str) -> list[str]:
    """Lower-cased, stop-word-free, stemmed terms in order."""
    return [stem(w) for w in words(text) if w not in STOPWORDS and len(w) > 1]


def f1_overlap(prediction: str, reference: str) -> float:
    """Token-overlap F1 on content terms (SQuAD-style), 0..1."""
    p, r = content_terms(prediction), content_terms(reference)
    if not p or not r:
        return 0.0
    common: dict[str, int] = {}
    rc: dict[str, int] = {}
    for t in r:
        rc[t] = rc.get(t, 0) + 1
    for t in p:
        if rc.get(t, 0) > 0:
            common[t] = common.get(t, 0) + 1
            rc[t] -= 1
    same = sum(common.values())
    if same == 0:
        return 0.0
    precision, recall = same / len(p), same / len(r)
    return 2 * precision * recall / (precision + recall)


_SENT = re.compile(r"(?<=[.!?])\s+(?=[\"'(\[]?[A-Z0-9])")


def split_sentences(text: str) -> list[str]:
    out: list[str] = []
    for line in text.split("\n"):
        out.extend(s.strip() for s in _SENT.split(line) if s.strip())
    return out


def lower_first(text: str) -> str:
    """Lower-cases the first letter for use mid-sentence, but keeps acronyms ("API keys")."""
    if len(text) > 1 and text[1].isupper():
        return text
    return text[:1].lower() + text[1:]
