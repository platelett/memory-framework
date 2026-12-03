"""Pure zero-dependency BM25 lexical search over entries for `mem find`."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable

from .model import Entry

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+")


def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for m in _TOKEN_RE.findall(text.lower()):
        if "\u4e00" <= m[0] <= "\u9fff" and len(m) > 1:
            # Character bigrams + unigrams for Chinese queries without external tokenizers
            tokens.extend(list(m))
            tokens.extend(m[i : i + 2] for i in range(len(m) - 1))
        else:
            tokens.append(m)
    return tokens


def bm25_search(
    entries: Iterable[Entry],
    query: str,
    *,
    limit: int = 10,
    k1: float = 1.5,
    b: float = 0.75,
) -> list[tuple[float, Entry]]:
    """Rank entries using BM25 with boosted weights for title, when, and scope."""
    q_tokens = _tokenize(query)
    if not q_tokens:
        return []

    entry_list = list(entries)
    if not entry_list:
        return []

    docs: list[list[str]] = []
    df: Counter[str] = Counter()
    for e in entry_list:
        # Boost title/when/scope by repeating tokens 2-3x
        doc_tokens = (
            _tokenize(e.title) * 3
            + _tokenize(e.when) * 3
            + _tokenize(f"{e.store} {e.scope} {e.slug} {e.legacy_id or ''}") * 2
            + _tokenize(e.body)
        )
        docs.append(doc_tokens)
        for tok in set(doc_tokens):
            df[tok] += 1

    n_docs = len(docs)
    avgdl = sum(len(d) for d in docs) / max(1, n_docs)

    scored: list[tuple[float, Entry]] = []
    for e, doc_tokens in zip(entry_list, docs):
        tf = Counter(doc_tokens)
        dl = len(doc_tokens)
        score = 0.0
        for qt in q_tokens:
            freq = tf.get(qt, 0)
            if freq == 0:
                continue
            idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
            denom = freq + k1 * (1.0 - b + b * dl / max(1.0, avgdl))
            score += idf * (freq * (k1 + 1.0) / denom)
        if score > 0.0:
            scored.append((score, e))

    scored.sort(key=lambda pair: (-pair[0], pair[1].uri))
    return scored[:limit]
