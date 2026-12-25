"""AgentLens L2 Fast Semantic Intent Matcher.

Zero heavy dependencies (pure Python stdlib):
- `TfidfNgramEmbedder`: character 2/3-grams + word tokens for mixed CJK/English text
  with sublinear TF, smoothed IDF, and cosine similarity.
- `OpenAICompatEmbedder`: optional OpenAI-compatible `/embeddings` client configured
  via `AGENTLENS_EMBED_BASE_URL` (or `AGENTLENS_EMBED_URL`), `AGENTLENS_EMBED_MODEL`,
  and optional `AGENTLENS_EMBED_API_KEY`, with SHA-256 in-memory cache, 1.5s timeout,
  and graceful fallback to `TfidfNgramEmbedder`.
- `IntentMatcher`: scores text against a policy's `IntentRule` using positive/negative
  example sets with margin and gray-zone detection.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Sequence

from agentlens.policy.schema import IntentRule

_PUNCT_RE = re.compile(r"[，。！？、；：\"'“”‘’（）()\[\]{}<>《》,!?;:/\\|`~@#$%^&*_+=-]+")
_WORD_RE = re.compile(r"[a-z0-9]+")
_EMBED_TIMEOUT_S = 1.5


@dataclass(frozen=True)
class IntentResult:
    hit: bool
    gray: bool
    pos_score: float
    neg_score: float
    margin: float
    best_pos: str
    best_neg: str
    backend: str


def _tokenize_mixed(text: str) -> list[str]:
    lowered = text.strip().lower()
    if not lowered:
        return []
    cleaned = _PUNCT_RE.sub(" ", lowered)
    compact = re.sub(r"\s+", "", cleaned)
    tokens: list[str] = []

    # Word tokens (English / numbers)
    for word in _WORD_RE.findall(cleaned):
        tokens.append(f"w:{word}")

    # Character 2-grams and 3-grams over whitespace-stripped text for CJK/English paraphrases
    length = len(compact)
    if length == 1:
        tokens.append(f"c1:{compact}")
    else:
        for i in range(length - 1):
            tokens.append(f"c2:{compact[i : i + 2]}")
        for i in range(length - 2):
            tokens.append(f"c3:{compact[i : i + 3]}")
    return tokens


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        dot += a * b
        norm_a += a * a
        norm_b += b * b
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    score = dot / (math.sqrt(norm_a) * math.sqrt(norm_b))
    return max(0.0, min(1.0, score))


def _sparse_cosine(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
    if not vec_a or not vec_b:
        return 0.0
    if len(vec_a) > len(vec_b):
        vec_a, vec_b = vec_b, vec_a
    dot = sum(val * vec_b[k] for k, val in vec_a.items() if k in vec_b)
    norm_a = math.sqrt(sum(v * v for v in vec_a.values()))
    norm_b = math.sqrt(sum(v * v for v in vec_b.values()))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    score = dot / (norm_a * norm_b)
    return max(0.0, min(1.0, score))


class TfidfNgramEmbedder:
    """Pure-stdlib sublinear TF-IDF char 2/3-gram + word cosine similarity scorer."""

    backend_name = "tfidf_ngram"

    def __init__(self, corpus: Sequence[str] = ()) -> None:
        self._idf: dict[str, float] = {}
        self.fit(corpus)

    def fit(self, corpus: Sequence[str]) -> None:
        docs = [text for text in corpus if text and text.strip()]
        n_docs = len(docs)
        if n_docs == 0:
            self._idf = {}
            return
        df: Counter[str] = Counter()
        for doc in docs:
            unique_tokens = set(_tokenize_mixed(doc))
            for tok in unique_tokens:
                df[tok] += 1
        # Smoothed IDF
        self._idf = {
            tok: math.log((n_docs + 1.0) / (count + 1.0)) + 1.0
            for tok, count in df.items()
        }

    def vectorize(self, text: str) -> dict[str, float]:
        tokens = _tokenize_mixed(text)
        if not tokens:
            return {}
        counts = Counter(tokens)
        vec: dict[str, float] = {}
        default_idf = math.log(2.0) + 1.0
        for tok, tf in counts.items():
            sublinear_tf = 1.0 + math.log(tf)
            idf = self._idf.get(tok, default_idf)
            vec[tok] = sublinear_tf * idf
        return vec

    def similarity(self, text_a: str, text_b: str) -> float:
        return _sparse_cosine(self.vectorize(text_a), self.vectorize(text_b))

    def score_against(
        self,
        text: str,
        positive_examples: Sequence[str],
        negative_examples: Sequence[str],
    ) -> tuple[float, str, float, str]:
        corpus = [p for p in positive_examples if p.strip()] + [
            n for n in negative_examples if n.strip()
        ]
        self.fit(corpus)
        query_vec = self.vectorize(text)
        best_pos = ""
        pos_score = 0.0
        for ex in positive_examples:
            ex_clean = ex.strip()
            if not ex_clean:
                continue
            sim = _sparse_cosine(query_vec, self.vectorize(ex_clean))
            if sim > pos_score:
                pos_score = sim
                best_pos = ex_clean

        best_neg = ""
        neg_score = 0.0
        for ex in negative_examples:
            ex_clean = ex.strip()
            if not ex_clean:
                continue
            sim = _sparse_cosine(query_vec, self.vectorize(ex_clean))
            if sim > neg_score:
                neg_score = sim
                best_neg = ex_clean

        return pos_score, best_pos, neg_score, best_neg


class OpenAICompatEmbedder:
    """Optional OpenAI-compatible `/embeddings` client with SHA-256 cache and 1.5s timeout."""

    backend_name = "openai_compat"

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        timeout_s: float = _EMBED_TIMEOUT_S,
    ) -> None:
        raw_url = (
            base_url
            if base_url is not None
            else (
                os.environ.get("AGENTLENS_EMBED_BASE_URL")
                or os.environ.get("AGENTLENS_EMBED_URL")
                or ""
            )
        )
        self.base_url = raw_url.strip().rstrip("/")
        self.model = (
            model if model is not None else os.environ.get("AGENTLENS_EMBED_MODEL", "")
        ).strip()
        self.api_key = (
            api_key
            if api_key is not None
            else os.environ.get("AGENTLENS_EMBED_API_KEY", "")
        ).strip()
        self.timeout_s = float(timeout_s)
        self._cache: dict[str, list[float]] = {}
        self._lock = threading.RLock()

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.model)

    def _endpoint(self) -> str:
        if self.base_url.endswith("/embeddings"):
            return self.base_url
        return f"{self.base_url}/embeddings"

    @staticmethod
    def _cache_key(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not self.is_configured:
            raise RuntimeError("OpenAICompatEmbedder is not configured")
        if not texts:
            return []

        results: dict[int, list[float]] = {}
        missing_indices: list[int] = []
        missing_texts: list[str] = []
        missing_keys: list[str] = []

        with self._lock:
            for idx, text in enumerate(texts):
                key = self._cache_key(text)
                cached = self._cache.get(key)
                if cached is not None:
                    results[idx] = cached
                else:
                    missing_indices.append(idx)
                    missing_texts.append(text)
                    missing_keys.append(key)

        if missing_texts:
            payload = json.dumps(
                {"model": self.model, "input": missing_texts},
                ensure_ascii=False,
            ).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            req = urllib.request.Request(
                self._endpoint(),
                data=payload,
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            data = body.get("data") or []
            if len(data) != len(missing_texts):
                raise ValueError(
                    f"Embedding response count mismatch: expected {len(missing_texts)}, got {len(data)}"
                )
            sorted_items = sorted(
                data, key=lambda item: int(item.get("index", 0))
            )
            with self._lock:
                for idx, key, item in zip(missing_indices, missing_keys, sorted_items):
                    vec = [float(x) for x in (item.get("embedding") or [])]
                    self._cache[key] = vec
                    results[idx] = vec

        return [results[i] for i in range(len(texts))]


class IntentMatcher:
    """Scores user input text against a policy's `IntentRule`."""

    def __init__(
        self,
        embed_fn: Callable[[Sequence[str]], list[list[float]]] | None = None,
        *,
        openai_embedder: OpenAICompatEmbedder | None = None,
    ) -> None:
        self._embed_fn = embed_fn
        self._openai_embedder = openai_embedder

    def _get_openai_embedder(self) -> OpenAICompatEmbedder:
        if self._openai_embedder is not None:
            return self._openai_embedder
        return OpenAICompatEmbedder()

    def active_backend_name(self, rule: IntentRule | None = None) -> str:
        if self._embed_fn is not None:
            return "openai_compat" if (rule and rule.backend == "openai_compat") else "custom"
        backend = rule.backend if rule is not None else "auto"
        if backend == "tfidf_ngram":
            return "tfidf_ngram"
        if self._get_openai_embedder().is_configured:
            return "openai_compat"
        return "tfidf_ngram"

    def _score_with_vectors(
        self,
        embedder_fn: Callable[[Sequence[str]], list[list[float]]],
        text: str,
        pos_examples: list[str],
        neg_examples: list[str],
    ) -> tuple[float, str, float, str]:
        all_texts = [text] + pos_examples + neg_examples
        vectors = embedder_fn(all_texts)
        query_vec = vectors[0]
        pos_vecs = vectors[1 : 1 + len(pos_examples)]
        neg_vecs = vectors[1 + len(pos_examples) :]

        best_pos = ""
        pos_score = 0.0
        for ex, vec in zip(pos_examples, pos_vecs):
            sim = _cosine_similarity(query_vec, vec)
            if sim > pos_score:
                pos_score = sim
                best_pos = ex

        best_neg = ""
        neg_score = 0.0
        for ex, vec in zip(neg_examples, neg_vecs):
            sim = _cosine_similarity(query_vec, vec)
            if sim > neg_score:
                neg_score = sim
                best_neg = ex

        return pos_score, best_pos, neg_score, best_neg

    def score(self, text: str, rule: IntentRule) -> IntentResult:
        pos_examples = [ex.strip() for ex in rule.positive_examples if ex and ex.strip()]
        neg_examples = [ex.strip() for ex in rule.negative_examples if ex and ex.strip()]

        if not text or not text.strip() or not pos_examples:
            return IntentResult(
                hit=False,
                gray=False,
                pos_score=0.0,
                neg_score=0.0,
                margin=0.0,
                best_pos="",
                best_neg="",
                backend=self.active_backend_name(rule),
            )

        backend_used = "tfidf_ngram"
        pos_score = 0.0
        neg_score = 0.0
        best_pos = ""
        best_neg = ""

        if self._embed_fn is not None:
            pos_score, best_pos, neg_score, best_neg = self._score_with_vectors(
                self._embed_fn, text, pos_examples, neg_examples
            )
            backend_used = self.active_backend_name(rule)
        elif rule.backend in ("auto", "openai_compat"):
            remote = self._get_openai_embedder()
            if remote.is_configured:
                try:
                    pos_score, best_pos, neg_score, best_neg = self._score_with_vectors(
                        remote.embed, text, pos_examples, neg_examples
                    )
                    backend_used = "openai_compat"
                except (
                    urllib.error.URLError,
                    TimeoutError,
                    OSError,
                    ValueError,
                    RuntimeError,
                    KeyError,
                ):
                    pos_score, best_pos, neg_score, best_neg = TfidfNgramEmbedder().score_against(
                        text, pos_examples, neg_examples
                    )
                    backend_used = "tfidf_ngram"
            else:
                pos_score, best_pos, neg_score, best_neg = TfidfNgramEmbedder().score_against(
                    text, pos_examples, neg_examples
                )
                backend_used = "tfidf_ngram"
        else:
            pos_score, best_pos, neg_score, best_neg = TfidfNgramEmbedder().score_against(
                text, pos_examples, neg_examples
            )
            backend_used = "tfidf_ngram"

        if not neg_examples:
            neg_score = 0.0
            margin = pos_score
        else:
            margin = pos_score - neg_score

        hit = pos_score >= rule.block_threshold and margin >= rule.min_margin
        gray = (
            not hit
            and pos_score >= rule.gray_threshold
            and (not neg_examples or margin >= rule.min_margin * 0.5)
        )
        return IntentResult(
            hit=hit,
            gray=gray,
            pos_score=round(pos_score, 4),
            neg_score=round(neg_score, 4),
            margin=round(margin, 4),
            best_pos=best_pos,
            best_neg=best_neg,
            backend=backend_used,
        )
