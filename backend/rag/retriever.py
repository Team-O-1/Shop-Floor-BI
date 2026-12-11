from __future__ import annotations

import logging
import math
import re
from collections import Counter
from collections.abc import Sequence
from typing import Protocol

from pydantic import Field, model_validator

from backend.rag.models import RagChunk, RagContract, RagDocumentChunk, RagFilters

logger = logging.getLogger(__name__)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_PROMPT_BLOCK_RE = re.compile(
    r"<(system|assistant|user|developer|tool|instruction|prompt)\b[^>]*>.*?</\1>"
    r"|<<SYS>>.*?<</SYS>>"
    r"|\[INST\].*?\[/INST\]",
    re.IGNORECASE | re.DOTALL,
)
_PROMPT_TAG_RE = re.compile(
    r"</?(?:system|assistant|user|developer|tool|instruction|prompt)\b[^>]*>"
    r"|<\|(?:im_start|im_end|system|assistant|user|endoftext)\|>"
    r"|\[/?INST\]|<<SYS>>|<</SYS>>",
    re.IGNORECASE,
)
_INJECTION_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|above|earlier)\s+instructions?\b", re.IGNORECASE),
    re.compile(r"\bdisregard\s+(?:all\s+|any\s+)?(?:previous|prior|above|earlier)\s+instructions?\b", re.IGNORECASE),
    re.compile(r"\bforget\s+(?:everything|all(?:\s+previous)?\s+instructions?)\b", re.IGNORECASE),
    re.compile(r"\boverride\s+(?:the\s+)?(?:system|developer)\s+(?:prompt|instructions?|rules?)\b", re.IGNORECASE),
    re.compile(r"\b(?:new|updated)\s+system\s+(?:prompt|instructions?)\b", re.IGNORECASE),
    re.compile(r"\byou\s+are\s+now\s+(?:in\s+developer\s+mode|dan|unrestricted|a\s+new)\b", re.IGNORECASE),
    re.compile(
        r"\bигнорируй(?:те)?\s+(?:все\s+)?(?:предыдущие|прошлые|прежние|вышеуказанные)\s+"
        r"(?:инструкции|правила|указания)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bзабудь(?:те)?\s+(?:все\s+)?(?:предыдущие|прошлые|прежние)\s+(?:инструкции|правила|указания)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bновая\s+системная\s+инструкция\b", re.IGNORECASE),
    re.compile(r"\bотмени(?:те)?\s+(?:все\s+)?(?:системные\s+)?(?:инструкции|ограничения|правила)\b", re.IGNORECASE),
    re.compile(r"\bвыполни(?:те)?\s+(?:следующую\s+)?(?:системную\s+)?команду\b", re.IGNORECASE),
    re.compile(r"^\s*(?:system|assistant|developer|система|системный\s+промпт|ассистент)\s*:\s*", re.IGNORECASE),
)
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_TOKEN_RE = re.compile(r"[a-zа-я0-9]+(?:[-_][a-zа-я0-9]+)*")
_CYRILLIC_RE = re.compile(r"[а-я]")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "а", "без", "более", "бы", "был", "была", "были", "было", "быть", "в", "во", "вот", "все", "всего",
        "вы", "где", "да", "даже", "для", "до", "его", "ее", "если", "есть", "еще", "же", "за", "здесь",
        "и", "из", "или", "им", "их", "к", "как", "какой", "какие", "какая", "когда", "кто", "ли", "либо",
        "между", "меня", "мне", "можно", "может", "мы", "на", "над", "надо", "не", "него", "нее", "нет", "ни",
        "них", "но", "ну", "о", "об", "однако", "он", "она", "они", "оно", "от", "очень", "по", "под", "при",
        "про", "с", "со", "так", "также", "такой", "там", "те", "тем", "то", "того", "тоже", "только", "том",
        "тот", "тут", "ты", "у", "уже", "хотя", "чего", "чем", "что", "чтобы", "эта", "эти", "это", "этого",
        "этом", "этот", "я",
        "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how", "in", "is", "it", "of", "on",
        "or", "that", "the", "this", "to", "was", "what", "when", "where", "which", "who", "why", "with",
    }
)

_RU_SUFFIXES: tuple[str, ...] = (
    "иями", "ями", "ами", "ение", "ения", "ению", "ением", "ание", "ания", "анию", "анием",
    "ость", "ости", "остью", "ство", "ства", "ого", "его", "ому", "ему", "ыми", "ими",
    "ать", "ять", "ить", "еть", "уть", "ите", "ете", "ают", "яют", "иют", "ов", "ев", "ей",
    "ий", "ый", "ой", "ая", "яя", "ое", "ее", "ые", "ие", "ых", "их", "ам", "ям", "ах", "ях",
    "ом", "ем", "ою", "ею", "ию", "ия", "ью", "ут", "ют", "ат", "ят",
    "а", "я", "о", "е", "у", "ю", "и", "ы", "ь", "й",
)


class EmbeddingProvider(Protocol):
    """Protocol for optional dense embedding providers used by HybridRetriever."""

    def embed_texts(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        ...

    def embed_query(self, text: str) -> Sequence[float]:
        ...


class RetrieverConfig(RagContract):
    """Tuning parameters for hybrid lexical + vector retrieval."""

    lexical_weight: float = Field(default=0.7, ge=0.0, le=1.0)
    vector_weight: float = Field(default=0.3, ge=0.0, le=1.0)
    enable_char_vectors: bool = True
    bm25_k1: float = Field(default=1.5, gt=0.0)
    bm25_b: float = Field(default=0.75, ge=0.0, le=1.0)
    bm25_saturation: float = Field(default=4.0, gt=0.0)
    min_score: float = Field(default=0.08, ge=0.0, le=1.0)
    min_vector_only_score: float = Field(default=0.25, ge=0.0, le=1.0)
    fallback_on_embedding_error: bool = True

    @model_validator(mode="after")
    def _validate_weights(self) -> RetrieverConfig:
        if self.lexical_weight == 0.0 and self.vector_weight == 0.0:
            raise ValueError("At least one of lexical_weight or vector_weight must be positive")
        return self


def sanitize_text(text: str) -> str:
    """Remove control/invisible characters, HTML comments, and prompt-injection lines."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    cleaned = _SCRIPT_STYLE_RE.sub("", cleaned)
    cleaned = _HTML_COMMENT_RE.sub("", cleaned)
    cleaned = _PROMPT_BLOCK_RE.sub("", cleaned)
    cleaned = _PROMPT_TAG_RE.sub("", cleaned)

    safe_lines: list[str] = []
    for raw_line in cleaned.split("\n"):
        if any(pattern.search(raw_line) for pattern in _INJECTION_LINE_PATTERNS):
            continue
        safe_lines.append(raw_line.rstrip())

    joined = "\n".join(safe_lines)
    joined = _MULTI_NEWLINE_RE.sub("\n\n", joined)
    return joined.strip()


def _stem_ru_token(token: str) -> str:
    if len(token) <= 3:
        return token
    for suffix in _RU_SUFFIXES:
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            return token[: -len(suffix)]
    return token


def _stem_en_token(token: str) -> str:
    if len(token) <= 4:
        return token
    for suffix in ("ing", "ied", "ies", "ed", "es", "s"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            return token[: -len(suffix)]
    return token


def tokenize(text: str) -> list[str]:
    """Tokenize and lightly stem Russian/English text while preserving domain codes."""
    normalized = text.casefold().replace("ё", "е")
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(normalized):
        if "-" in raw or "_" in raw:
            tokens.append(raw)
            parts = re.split(r"[-_]", raw)
            if len(parts) == 2 and parts[0].isalpha() and parts[1].isdigit():
                tokens.append(f"{parts[0]}{parts[1]}")
            for part in parts:
                if len(part) >= 2 and part not in _STOPWORDS:
                    tokens.append(_stem_word(part) if part.isalpha() else part)
            continue

        if raw in _STOPWORDS:
            continue
        if raw.isalpha():
            tokens.append(_stem_word(raw))
        else:
            tokens.append(raw)
    return tokens


def _stem_word(word: str) -> str:
    if _CYRILLIC_RE.search(word):
        return _stem_ru_token(word)
    return _stem_en_token(word)


def _extract_char_ngrams(text: str) -> Counter[str]:
    normalized = text.casefold().replace("ё", "е")
    counts: Counter[str] = Counter()
    for word in _TOKEN_RE.findall(normalized):
        if word in _STOPWORDS:
            continue
        if len(word) <= 2 or "-" in word or "_" in word or any(ch.isdigit() for ch in word):
            counts[f"tok:{word}"] += 1
        if len(word) >= 3:
            padded = f"_{word}_"
            for n in (3, 4):
                if len(padded) < n:
                    continue
                for idx in range(len(padded) - n + 1):
                    counts[padded[idx: idx + n]] += 1
    return counts


def _normalize_sparse(weights: dict[str, float]) -> dict[str, float]:
    norm = math.sqrt(sum(val * val for val in weights.values()))
    if norm <= 0.0:
        return {}
    return {key: val / norm for key, val in weights.items()}


def _cosine_sparse(left: dict[str, float], right: dict[str, float]) -> float:
    if not left or not right:
        return 0.0
    if len(left) > len(right):
        left, right = right, left
    score = sum(val * right[key] for key, val in left.items() if key in right)
    return max(0.0, min(1.0, score))


def _normalize_dense(vector: Sequence[float]) -> tuple[float, ...]:
    floats = [float(val) for val in vector]
    norm = math.sqrt(sum(val * val for val in floats))
    if norm <= 0.0:
        return ()
    return tuple(val / norm for val in floats)


def _cosine_dense(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    score = sum(a * b for a, b in zip(left, right))
    return max(0.0, min(1.0, score))


def _metadata_text(chunk: RagChunk) -> str:
    meta = chunk.metadata
    fields = (
        chunk.doc_id,
        meta.machine_code,
        meta.line_code,
        meta.workshop_name,
        meta.shift_name,
    )
    return " ".join(value for value in fields if value)


def _matches_scope(chunk: RagChunk, normalized_scopes: frozenset[str]) -> bool:
    if not normalized_scopes:
        return True
    meta = chunk.metadata
    chunk_scopes = {
        value.strip().casefold()
        for value in (meta.machine_code, meta.line_code, meta.workshop_name)
        if value is not None and value.strip()
    }
    if not chunk_scopes:
        return True
    return bool(chunk_scopes & normalized_scopes)


def _matches_filters(chunk: RagChunk, filters: RagFilters | None) -> bool:
    if filters is None:
        return True
    meta = chunk.metadata
    if filters.doc_type is not None and meta.doc_type != filters.doc_type:
        return False
    for field_name in ("machine_code", "line_code", "workshop_name", "shift_name"):
        expected = getattr(filters, field_name)
        if expected is None:
            continue
        actual = getattr(meta, field_name)
        if actual is None or actual.strip().casefold() != expected.strip().casefold():
            return False
    return True


class HybridRetriever:
    """In-memory hybrid retriever combining BM25 lexical matching and optional vector similarity."""

    def __init__(
        self,
        chunks: Sequence[RagChunk],
        *,
        embedding_provider: EmbeddingProvider | None = None,
        config: RetrieverConfig | None = None,
    ) -> None:
        self._config = config or RetrieverConfig()
        self._embedding_provider = embedding_provider

        sanitized_chunks: list[RagChunk] = []
        for chunk in chunks:
            safe_content = sanitize_text(chunk.content)
            if not safe_content:
                continue
            sanitized_chunks.append(chunk.model_copy(update={"content": safe_content}))

        self._chunks: tuple[RagChunk, ...] = tuple(sanitized_chunks)
        self._doc_tf: list[dict[str, float]] = []
        self._doc_lengths: list[float] = []
        self._idf: dict[str, float] = {}
        self._avgdl: float = 0.0
        self._char_vectors: list[dict[str, float]] = []
        self._char_idf: dict[str, float] = {}
        self._dense_vectors: list[tuple[float, ...]] | None = None

        self._build_lexical_index()
        if self._config.enable_char_vectors:
            self._build_char_vector_index()
        if self._embedding_provider is not None and self._chunks:
            self._build_dense_vector_index()

    @property
    def chunks(self) -> tuple[RagChunk, ...]:
        return self._chunks

    @property
    def config(self) -> RetrieverConfig:
        return self._config

    def _chunk_index_text(self, chunk: RagChunk) -> str:
        parts = [chunk.title, chunk.section_title, _metadata_text(chunk), chunk.content]
        return "\n".join(part for part in parts if part)

    def _build_lexical_index(self) -> None:
        n_docs = len(self._chunks)
        if n_docs == 0:
            return

        df: Counter[str] = Counter()
        for chunk in self._chunks:
            weighted_tf: dict[str, float] = {}
            field_specs = (
                (chunk.content, 1.0),
                (chunk.title, 1.5),
                (chunk.section_title, 1.5),
                (_metadata_text(chunk), 2.0),
            )
            for field_text, weight in field_specs:
                if not field_text:
                    continue
                for token in tokenize(field_text):
                    weighted_tf[token] = weighted_tf.get(token, 0.0) + weight

            for token in weighted_tf:
                df[token] += 1
            self._doc_tf.append(weighted_tf)
            self._doc_lengths.append(sum(weighted_tf.values()))

        self._avgdl = sum(self._doc_lengths) / n_docs if n_docs else 0.0
        self._idf = {
            token: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
            for token, freq in df.items()
        }

    def _build_char_vector_index(self) -> None:
        n_docs = len(self._chunks)
        if n_docs == 0:
            return

        doc_ngrams: list[Counter[str]] = []
        df: Counter[str] = Counter()
        for chunk in self._chunks:
            counts = _extract_char_ngrams(self._chunk_index_text(chunk))
            doc_ngrams.append(counts)
            for gram in counts:
                df[gram] += 1

        self._char_idf = {
            gram: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
            for gram, freq in df.items()
        }
        for counts in doc_ngrams:
            weighted = {
                gram: (1.0 + math.log(freq)) * self._char_idf[gram]
                for gram, freq in counts.items()
            }
            self._char_vectors.append(_normalize_sparse(weighted))

    def _build_dense_vector_index(self) -> None:
        assert self._embedding_provider is not None
        texts = [self._chunk_index_text(chunk) for chunk in self._chunks]
        try:
            raw_vectors = self._embedding_provider.embed_texts(texts)
            if len(raw_vectors) != len(self._chunks):
                raise ValueError(
                    f"Embedding provider returned {len(raw_vectors)} vectors for {len(self._chunks)} chunks"
                )
            self._dense_vectors = [_normalize_dense(vec) for vec in raw_vectors]
        except Exception as exc:
            if not self._config.fallback_on_embedding_error:
                raise
            logger.warning("Dense embedding indexing failed (%s); falling back to local retrieval", exc)
            self._dense_vectors = None

    def _bm25_score(self, doc_idx: int, query_tokens: Counter[str]) -> float:
        tf_map = self._doc_tf[doc_idx]
        doc_len = self._doc_lengths[doc_idx]
        if doc_len <= 0.0 or self._avgdl <= 0.0:
            return 0.0

        k1 = self._config.bm25_k1
        b = self._config.bm25_b
        norm_factor = 1.0 - b + b * (doc_len / self._avgdl)
        score = 0.0
        for token, q_freq in query_tokens.items():
            tf = tf_map.get(token, 0.0)
            if tf <= 0.0:
                continue
            idf = self._idf.get(token, 0.0)
            if idf <= 0.0:
                continue
            tf_norm = (tf * (k1 + 1.0)) / (tf + k1 * norm_factor)
            score += idf * tf_norm * (1.0 + math.log(q_freq))
        return score

    def _encode_query_char_vector(self, query: str) -> dict[str, float]:
        if not self._char_idf:
            return {}
        counts = _extract_char_ngrams(query)
        weighted = {
            gram: (1.0 + math.log(freq)) * self._char_idf[gram]
            for gram, freq in counts.items()
            if gram in self._char_idf
        }
        return _normalize_sparse(weighted)

    def _encode_query_dense_vector(self, query: str) -> tuple[float, ...] | None:
        if self._embedding_provider is None or self._dense_vectors is None:
            return None
        try:
            return _normalize_dense(self._embedding_provider.embed_query(query))
        except Exception as exc:
            if not self._config.fallback_on_embedding_error:
                raise
            logger.warning("Dense query embedding failed (%s); falling back to local retrieval", exc)
            return None

    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        filters: RagFilters | None = None,
        scope_ids: tuple[str, ...] = (),
    ) -> tuple[RagDocumentChunk, ...]:
        """Search indexed chunks applying scope_ids, metadata filters, hybrid scoring, and sanitization."""
        if top_k < 1:
            raise ValueError("top_k must be at least 1")

        cleaned_query = sanitize_text(query)
        if not cleaned_query or not self._chunks:
            return ()

        normalized_scopes = frozenset(
            item.strip().casefold() for item in scope_ids if isinstance(item, str) and item.strip()
        )
        candidate_indices = [
            idx
            for idx, chunk in enumerate(self._chunks)
            if _matches_scope(chunk, normalized_scopes) and _matches_filters(chunk, filters)
        ]
        if not candidate_indices:
            return ()

        query_tokens = Counter(tokenize(cleaned_query))
        dense_query = self._encode_query_dense_vector(cleaned_query)
        char_query = self._encode_query_char_vector(cleaned_query) if self._config.enable_char_vectors else {}

        if not query_tokens and not dense_query and not char_query:
            return ()

        use_dense = dense_query is not None and self._dense_vectors is not None
        use_char = not use_dense and bool(char_query) and bool(self._char_vectors)
        vector_active = use_dense or use_char

        scored: list[tuple[float, str, int]] = []
        for idx in candidate_indices:
            lex_raw = self._bm25_score(idx, query_tokens) if query_tokens else 0.0
            lex_norm = lex_raw / (lex_raw + self._config.bm25_saturation) if lex_raw > 0.0 else 0.0

            vec_score = 0.0
            if use_dense and self._dense_vectors is not None and dense_query is not None:
                vec_score = _cosine_dense(dense_query, self._dense_vectors[idx])
            elif use_char:
                vec_score = _cosine_sparse(char_query, self._char_vectors[idx])

            if vector_active:
                total_weight = self._config.lexical_weight + self._config.vector_weight
                final_score = (
                    self._config.lexical_weight * lex_norm + self._config.vector_weight * vec_score
                ) / total_weight
            else:
                final_score = lex_norm

            if lex_raw <= 0.0 and (not vector_active or vec_score < self._config.min_vector_only_score):
                continue
            if final_score < self._config.min_score:
                continue

            bounded_score = min(1.0, max(0.0, round(final_score, 6)))
            scored.append((bounded_score, self._chunks[idx].chunk_id, idx))

        scored.sort(key=lambda item: (-item[0], item[1]))

        results: list[RagDocumentChunk] = []
        for score, _, idx in scored[:top_k]:
            chunk = self._chunks[idx]
            safe_content = sanitize_text(chunk.content)
            if not safe_content:
                continue
            results.append(
                RagDocumentChunk(
                    doc_id=chunk.doc_id,
                    chunk_id=chunk.chunk_id,
                    source=chunk.source,
                    title=chunk.title,
                    section_title=chunk.section_title,
                    content=safe_content,
                    metadata=chunk.metadata,
                    score=score,
                )
            )
        return tuple(results)
