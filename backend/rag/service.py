from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from backend.rag.chunker import chunk_documents, load_knowledge_base
from backend.rag.models import RagChunk, RagDocument, RagFilters, RagSearchResult
from backend.rag.retriever import EmbeddingProvider, HybridRetriever, RetrieverConfig, sanitize_text


class KnowledgeBaseService:
    """Domain search service over the shop-floor knowledge base."""

    def __init__(self, retriever: HybridRetriever) -> None:
        self._retriever = retriever

    @classmethod
    def from_directory(
        cls,
        kb_dir: Path,
        *,
        max_chunk_chars: int = 600,
        overlap_chars: int = 80,
        embedding_provider: EmbeddingProvider | None = None,
        config: RetrieverConfig | None = None,
    ) -> KnowledgeBaseService:
        """Load, chunk, and index all markdown knowledge base documents from a directory."""
        documents = load_knowledge_base(kb_dir)
        return cls.from_documents(
            documents,
            max_chunk_chars=max_chunk_chars,
            overlap_chars=overlap_chars,
            embedding_provider=embedding_provider,
            config=config,
        )

    @classmethod
    def from_documents(
        cls,
        documents: Sequence[RagDocument],
        *,
        max_chunk_chars: int = 600,
        overlap_chars: int = 80,
        embedding_provider: EmbeddingProvider | None = None,
        config: RetrieverConfig | None = None,
    ) -> KnowledgeBaseService:
        """Chunk and index an in-memory sequence of RagDocument objects."""
        chunks = chunk_documents(
            documents,
            max_chunk_chars=max_chunk_chars,
            overlap_chars=overlap_chars,
        )
        return cls.from_chunks(
            chunks,
            embedding_provider=embedding_provider,
            config=config,
        )

    @classmethod
    def from_chunks(
        cls,
        chunks: Sequence[RagChunk],
        *,
        embedding_provider: EmbeddingProvider | None = None,
        config: RetrieverConfig | None = None,
    ) -> KnowledgeBaseService:
        """Build a KnowledgeBaseService directly from pre-chunked RagChunk items."""
        retriever = HybridRetriever(
            chunks,
            embedding_provider=embedding_provider,
            config=config,
        )
        return cls(retriever)

    @property
    def chunks(self) -> tuple[RagChunk, ...]:
        return self._retriever.chunks

    def search_docs(
        self,
        query: str,
        top_k: int = 5,
        filters: RagFilters | Mapping[str, Any] | None = None,
        scope_ids: Sequence[str] = (),
    ) -> RagSearchResult:
        """Search knowledge base chunks with metadata filtering, scope enforcement, and sanitization."""
        if top_k < 1:
            raise ValueError("top_k must be at least 1")

        parsed_filters = _normalize_filters(filters)
        normalized_scopes = tuple(
            item.strip() for item in scope_ids if isinstance(item, str) and item.strip()
        )
        cleaned_query = sanitize_text(query)
        if not cleaned_query:
            return RagSearchResult(query="", chunks=())

        hits = self._retriever.retrieve(
            cleaned_query,
            top_k=top_k,
            filters=parsed_filters,
            scope_ids=normalized_scopes,
        )
        return RagSearchResult(query=cleaned_query, chunks=hits)


def _normalize_filters(filters: RagFilters | Mapping[str, Any] | None) -> RagFilters | None:
    if filters is None:
        return None
    if isinstance(filters, RagFilters):
        return filters
    return RagFilters.model_validate(dict(filters))
