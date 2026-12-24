"""Shared text utilities: tokenising, URL normalisation and local similarity ranking."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_WORD = re.compile(r"[a-z0-9][a-z0-9+\-#.]{1,}", re.IGNORECASE)
STOPWORDS = frozenset(
    """the and for are but not you all any can had her was one our out has have been from
    with that this they will would there their what about which when your than then them
    these those into more also some such only over very just like make made most much many
    does did doing done being were where while who whom how its it's can't don't isn't i'm
    use used using new via per etc will may might should could""".split()
)
_TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid", "ref", "ref_src"}


def tokenize(text: str) -> list[str]:
    tokens = [t.lower().strip(".-") for t in _WORD.findall(text or "")]
    return [t for t in tokens if len(t) >= 3 and t not in STOPWORDS and not t.isdigit()]


def normalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw if "://" in raw else f"https://{raw}")
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query) if k.lower() not in _TRACKING))
    path = parts.path.rstrip("/") or ""
    return urlunsplit((parts.scheme.lower(), host, path, query, ""))


def content_hash(*parts: str) -> str:
    normalized = " ".join(" ".join(tokenize(part)) for part in parts)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _tf(tokens: Sequence[str]) -> Counter[str]:
    return Counter(tokens)


def rank(query: str, documents: Sequence[tuple[str, str]]) -> dict[str, float]:
    """TF-IDF cosine ranking of ``(id, text)`` documents against a query (local, no network)."""
    q_tokens = tokenize(query)
    if not q_tokens or not documents:
        return {}
    doc_tokens = {doc_id: tokenize(text) for doc_id, text in documents}
    df: Counter[str] = Counter()
    for tokens in doc_tokens.values():
        df.update(set(tokens))
    n_docs = len(documents)

    def vector(tokens: Sequence[str]) -> dict[str, float]:
        counts = _tf(tokens)
        return {t: (1 + math.log(c)) * (math.log((1 + n_docs) / (1 + df.get(t, 0))) + 1) for t, c in counts.items()}

    q_vec = vector(q_tokens)
    q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
    scores: dict[str, float] = {}
    for doc_id, tokens in doc_tokens.items():
        if not tokens:
            continue
        d_vec = vector(tokens)
        dot = sum(w * d_vec.get(t, 0.0) for t, w in q_vec.items())
        if dot <= 0:
            continue
        d_norm = math.sqrt(sum(v * v for v in d_vec.values())) or 1.0
        scores[doc_id] = dot / (q_norm * d_norm)
    return scores


def overlap_terms(a: str, b: str, limit: int = 8) -> list[str]:
    shared = Counter(tokenize(a)) & Counter(tokenize(b))
    return [term for term, _ in shared.most_common(limit)]


def jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def extractive_summary(text: str, max_sentences: int = 3, max_chars: int = 600) -> str:
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", text or "")) if len(s.strip()) > 25]
    if not sentences:
        return (text or "").strip()[:max_chars]
    freq = Counter(tokenize(text))
    scored = []
    for index, sentence in enumerate(sentences):
        toks = tokenize(sentence)
        score = sum(freq[t] for t in toks) / (len(toks) or 1)
        scored.append((score - index * 0.01, index, sentence))
    top = sorted(sorted(scored, reverse=True)[:max_sentences], key=lambda x: x[1])
    return " ".join(s for _, _, s in top)[:max_chars]
