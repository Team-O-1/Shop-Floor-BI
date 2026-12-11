from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

DocType = Literal["incidents_log", "equipment_manuals", "shop_floor_playbooks"]


def _normalize_optional_text(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


def _require_non_blank(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("Value must not be blank")
    return stripped


class RagContract(BaseModel):
    """Base contract for all immutable RAG data models."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class RagChunkMetadata(RagContract):
    """Domain metadata attached to every knowledge base document and chunk."""

    machine_code: str | None = None
    line_code: str | None = None
    workshop_name: str | None = None
    shift_name: str | None = None
    doc_type: DocType
    timestamp: str = Field(min_length=1)

    @field_validator("machine_code", "line_code", "workshop_name", "shift_name", mode="before")
    @classmethod
    def _clean_optional_fields(cls, value: object) -> object:
        return _normalize_optional_text(value)

    @field_validator("timestamp")
    @classmethod
    def _validate_iso_timestamp(cls, value: str) -> str:
        stripped = _require_non_blank(value)
        datetime.fromisoformat(stripped)
        return stripped


class RagDocument(RagContract):
    """Parsed knowledge base document prior to chunking."""

    doc_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    source: str = Field(min_length=1)
    content: str = Field(min_length=1)
    metadata: RagChunkMetadata

    @field_validator("doc_id", "title", "source", "content")
    @classmethod
    def _validate_text_fields(cls, value: str) -> str:
        return _require_non_blank(value)


class RagChunk(RagContract):
    """Deterministic text chunk produced by the knowledge base chunker."""

    doc_id: str = Field(min_length=1)
    chunk_id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    title: str = ""
    section_title: str = ""
    content: str = Field(min_length=1)
    metadata: RagChunkMetadata

    @field_validator("doc_id", "chunk_id", "source", "content")
    @classmethod
    def _validate_required_fields(cls, value: str) -> str:
        return _require_non_blank(value)

    @field_validator("title", "section_title")
    @classmethod
    def _strip_headings(cls, value: str) -> str:
        return value.strip()


class RagDocumentChunk(RagChunk):
    """Scored knowledge base chunk returned by the RAG retriever."""

    score: float = Field(default=0.0, ge=0.0)


class RagFilters(RagContract):
    """Optional metadata filters for narrowing RAG retrieval."""

    machine_code: str | None = None
    line_code: str | None = None
    workshop_name: str | None = None
    shift_name: str | None = None
    doc_type: DocType | None = None

    @field_validator("machine_code", "line_code", "workshop_name", "shift_name", "doc_type", mode="before")
    @classmethod
    def _clean_optional_filters(cls, value: object) -> object:
        return _normalize_optional_text(value)


class RagSearchResult(RagContract):
    """Result container returned by the RAG search service."""

    query: str
    chunks: tuple[RagDocumentChunk, ...] = ()
