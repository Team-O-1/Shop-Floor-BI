from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from backend.rag.models import RagChunk, RagChunkMetadata, RagDocument

REQUIRED_FRONTMATTER_KEYS: tuple[str, ...] = ("doc_id", "title", "doc_type", "timestamp")
OPTIONAL_FRONTMATTER_KEYS: tuple[str, ...] = ("machine_code", "line_code", "workshop_name", "shift_name")
ALLOWED_FRONTMATTER_KEYS: frozenset[str] = frozenset((*REQUIRED_FRONTMATTER_KEYS, *OPTIONAL_FRONTMATTER_KEYS))
_NULL_LITERALS: frozenset[str] = frozenset({"", "null", "~"})
_SENTENCE_SEPARATORS: tuple[str, ...] = (". ", "! ", "? ")


def _parse_frontmatter_value(raw_value: str) -> str | None:
    cleaned = raw_value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
        cleaned = cleaned[1:-1].strip()
    if cleaned.lower() in _NULL_LITERALS:
        return None
    return cleaned


def _parse_frontmatter(lines: list[str], *, source: str) -> tuple[dict[str, str | None], int]:
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"{source}: missing frontmatter start delimiter '---'")

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError(f"{source}: missing frontmatter closing delimiter '---'")

    meta: dict[str, str | None] = {}
    for line in lines[1:end_idx]:
        if not line.strip():
            continue
        if ":" not in line:
            raise ValueError(f"{source}: malformed frontmatter line {line!r}")
        raw_key, raw_value = line.split(":", 1)
        key = raw_key.strip()
        if key not in ALLOWED_FRONTMATTER_KEYS:
            raise ValueError(f"{source}: unexpected frontmatter key {key!r}")
        if key in meta:
            raise ValueError(f"{source}: duplicate frontmatter key {key!r}")
        meta[key] = _parse_frontmatter_value(raw_value)

    missing = [key for key in REQUIRED_FRONTMATTER_KEYS if not meta.get(key)]
    if missing:
        raise ValueError(f"{source}: missing required frontmatter keys: {', '.join(missing)}")

    return meta, end_idx


def parse_markdown_document(text: str, *, source: str) -> RagDocument:
    """Parse a markdown document with flat key-value frontmatter into a RagDocument."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    meta, end_idx = _parse_frontmatter(lines, source=source)

    body = "\n".join(lines[end_idx + 1:]).strip()
    if not body:
        raise ValueError(f"{source}: document body must not be empty")

    metadata = RagChunkMetadata(
        machine_code=meta.get("machine_code"),
        line_code=meta.get("line_code"),
        workshop_name=meta.get("workshop_name"),
        shift_name=meta.get("shift_name"),
        doc_type=meta["doc_type"],  # type: ignore[arg-type]
        timestamp=meta["timestamp"] or "",
    )
    return RagDocument(
        doc_id=meta["doc_id"] or "",
        title=meta["title"] or "",
        source=source,
        content=body,
        metadata=metadata,
    )


def load_knowledge_base(kb_dir: Path) -> tuple[RagDocument, ...]:
    """Load and validate all markdown documents from the knowledge base directory."""
    if not kb_dir.exists():
        raise FileNotFoundError(f"Knowledge base directory not found: {kb_dir}")
    if not kb_dir.is_dir():
        raise NotADirectoryError(f"Knowledge base path is not a directory: {kb_dir}")

    documents: list[RagDocument] = []
    seen_doc_ids: set[str] = set()
    for path in sorted(kb_dir.rglob("*.md")):
        source = path.relative_to(kb_dir).as_posix()
        document = parse_markdown_document(path.read_text(encoding="utf-8"), source=source)
        if document.doc_id in seen_doc_ids:
            raise ValueError(f"Duplicate doc_id {document.doc_id!r} in {source}")
        seen_doc_ids.add(document.doc_id)
        documents.append(document)

    return tuple(documents)


def _split_sections(content: str, *, title: str) -> list[tuple[str, str]]:
    sections: list[tuple[str, str]] = []
    current_heading = ""
    buffer: list[str] = []
    seen_h1 = False
    normalized_title = title.strip()

    for line in content.split("\n"):
        if not seen_h1 and line.startswith("# "):
            seen_h1 = True
            if line[2:].strip() == normalized_title:
                continue
            buffer.append(line)
        elif line.startswith("## "):
            body = "\n".join(buffer).strip()
            if body:
                sections.append((current_heading, body))
            current_heading = line[3:].strip()
            buffer = []
        else:
            buffer.append(line)

    tail = "\n".join(buffer).strip()
    if tail:
        sections.append((current_heading, tail))

    return sections


def _find_split_end(text: str, start: int, hard_end: int, min_cut: int) -> int:
    search_from = start + min_cut
    for separator in ("\n\n", "\n"):
        pos = text.rfind(separator, search_from, hard_end)
        if pos != -1:
            return pos

    sentence_pos = max(text.rfind(sep, search_from, hard_end) for sep in _SENTENCE_SEPARATORS)
    if sentence_pos != -1:
        return sentence_pos + 1

    space_pos = text.rfind(" ", search_from, hard_end)
    if space_pos != -1:
        return space_pos

    return hard_end


def _advance_start(text: str, prev_start: int, end: int, overlap_chars: int) -> int:
    if overlap_chars <= 0:
        next_start = end
    else:
        raw_next = max(prev_start + 1, end - overlap_chars)
        if raw_next > 0 and not text[raw_next - 1].isspace() and not text[raw_next].isspace():
            space_pos = text.find(" ", raw_next, end)
            next_start = space_pos + 1 if space_pos != -1 else raw_next
        else:
            next_start = raw_next

    while next_start < len(text) and text[next_start].isspace():
        next_start += 1
    return max(next_start, prev_start + 1)


def _split_text_with_overlap(text: str, *, max_chars: int, overlap_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]

    parts: list[str] = []
    start = 0
    min_cut = max(1, max_chars // 3)
    text_len = len(text)

    while start < text_len:
        hard_end = min(start + max_chars, text_len)
        if hard_end == text_len:
            tail = text[start:hard_end].strip()
            if tail:
                parts.append(tail)
            break

        end = _find_split_end(text, start, hard_end, min_cut)
        piece = text[start:end].strip()
        if piece:
            parts.append(piece)

        start = _advance_start(text, start, end, overlap_chars)

    return parts


def chunk_document(
    document: RagDocument,
    *,
    max_chunk_chars: int = 600,
    overlap_chars: int = 80,
) -> tuple[RagChunk, ...]:
    """Split a RagDocument into deterministic section-aware chunks preserving metadata."""
    if max_chunk_chars < 100:
        raise ValueError("max_chunk_chars must be at least 100")
    if overlap_chars < 0 or overlap_chars >= max_chunk_chars:
        raise ValueError("overlap_chars must satisfy 0 <= overlap_chars < max_chunk_chars")

    sections = _split_sections(document.content, title=document.title)
    if not sections:
        raise ValueError(f"{document.source}: document contains no chunkable text")

    chunks: list[RagChunk] = []
    for section_idx, (section_title, section_body) in enumerate(sections, start=1):
        sub_chunks = _split_text_with_overlap(
            section_body,
            max_chars=max_chunk_chars,
            overlap_chars=overlap_chars,
        )
        for part_idx, part in enumerate(sub_chunks, start=1):
            chunks.append(
                RagChunk(
                    doc_id=document.doc_id,
                    chunk_id=f"{document.doc_id}::sec{section_idx:02d}::{part_idx:02d}",
                    source=document.source,
                    title=document.title,
                    section_title=section_title,
                    content=part,
                    metadata=document.metadata,
                )
            )

    return tuple(chunks)


def chunk_documents(
    documents: Iterable[RagDocument],
    *,
    max_chunk_chars: int = 600,
    overlap_chars: int = 80,
) -> tuple[RagChunk, ...]:
    """Chunk an iterable of RagDocument objects and ensure globally unique chunk_ids."""
    all_chunks: list[RagChunk] = []
    seen_chunk_ids: set[str] = set()

    for document in documents:
        for chunk in chunk_document(
            document,
            max_chunk_chars=max_chunk_chars,
            overlap_chars=overlap_chars,
        ):
            if chunk.chunk_id in seen_chunk_ids:
                raise ValueError(f"Duplicate chunk_id generated: {chunk.chunk_id!r}")
            seen_chunk_ids.add(chunk.chunk_id)
            all_chunks.append(chunk)

    return tuple(all_chunks)
