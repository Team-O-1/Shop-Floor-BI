from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.rag import (
    RagChunkMetadata,
    RagDocument,
    RagDocumentChunk,
    RagFilters,
    RagSearchResult,
    chunk_document,
    chunk_documents,
    load_knowledge_base,
    parse_markdown_document,
)

KB_DIR = Path(__file__).resolve().parents[2] / "data" / "knowledge_base"


def _make_metadata(**overrides: object) -> RagChunkMetadata:
    payload: dict[str, object] = {
        "machine_code": "S-102",
        "line_code": "L-A",
        "workshop_name": "Участок А",
        "shift_name": "Смена 2",
        "doc_type": "incidents_log",
        "timestamp": "2026-12-09T14:15:00+03:00",
    }
    payload.update(overrides)
    return RagChunkMetadata(**payload)  # type: ignore[arg-type]


def test_models_forbid_extra_fields_freeze_and_reject_nan() -> None:
    meta = _make_metadata(machine_code="  ", shift_name="null")
    assert meta.machine_code is None
    assert meta.shift_name == "null"

    with pytest.raises(ValidationError):
        RagChunkMetadata(
            doc_type="incidents_log",
            timestamp="2026-12-09T14:15:00+03:00",
            unknown_field="x",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        RagChunkMetadata(
            doc_type="incidents_log",
            timestamp="not-an-iso-timestamp",
        )

    hit = RagDocumentChunk(
        doc_id="INC-1",
        chunk_id="INC-1::sec01::01",
        source="incidents_log/inc.md",
        title="Инцидент",
        section_title="Симптомы",
        content="Длительный простой станка S-102.",
        score=0.95,
        metadata=_make_metadata(),
    )
    with pytest.raises(ValidationError):
        hit.score = 0.5  # type: ignore[misc]

    with pytest.raises(ValidationError):
        RagDocumentChunk(
            doc_id="INC-1",
            chunk_id="INC-1::sec01::01",
            source="incidents_log/inc.md",
            content="Текст",
            score=float("nan"),
            metadata=_make_metadata(),
        )

    filters = RagFilters(machine_code="  ", doc_type="shop_floor_playbooks")
    assert filters.machine_code is None
    assert filters.doc_type == "shop_floor_playbooks"

    result = RagSearchResult(query="простой S-102", chunks=(hit,))
    assert result.chunks[0].doc_id == "INC-1"


def test_load_and_chunk_real_knowledge_base() -> None:
    documents = load_knowledge_base(KB_DIR)
    assert len(documents) == 16
    assert len({doc.doc_id for doc in documents}) == 16

    chunks_first = chunk_documents(documents)
    chunks_second = chunk_documents(documents)
    assert chunks_first == chunks_second
    assert len(chunks_first) == 39
    assert len({chunk.chunk_id for chunk in chunks_first}) == 39

    inc_chunks = [chunk for chunk in chunks_first if chunk.doc_id == "INC-2026-001"]
    assert len(inc_chunks) == 3
    assert inc_chunks[0].metadata.machine_code == "S-102"
    assert inc_chunks[0].metadata.line_code == "L-A"
    assert inc_chunks[0].metadata.workshop_name == "Участок А"
    assert inc_chunks[0].metadata.shift_name == "Смена 2"
    assert inc_chunks[0].metadata.doc_type == "incidents_log"
    assert inc_chunks[0].section_title == "Симптомы и показатели смены"
    assert inc_chunks[0].chunk_id == "INC-2026-001::sec01::01"

    pb_chunks = [chunk for chunk in chunks_first if chunk.doc_id == "PB-DEFECT-001"]
    assert len(pb_chunks) == 2
    assert pb_chunks[0].metadata.machine_code is None
    assert pb_chunks[0].metadata.line_code is None
    assert pb_chunks[0].metadata.workshop_name is None
    assert pb_chunks[0].metadata.shift_name is None


@pytest.mark.parametrize(
    "raw_markdown",
    [
        "# Заголовок без frontmatter\n\n## Секция\nТекст.",
        "---\ndoc_id: DOC-1\ntitle: Тест\n\n# Тест\nТекст.",
        "---\ndoc_id: DOC-1\ndoc_id: DOC-2\ntitle: Тест\ndoc_type: incidents_log\ntimestamp: 2026-12-01\n---\nТекст",
        "---\ndoc_id: DOC-1\ntitle: Тест\ndoc_type: incidents_log\ntimestamp: 2026-12-01\nextra: 1\n---\nТекст",
        "---\ndoc_id: DOC-1\ntitle: Тест\ndoc_type: incidents_log\n---\n## Секция\nТекст.",
        "---\ndoc_id: DOC-1\ntitle: Тест\ndoc_type: unknown_type\ntimestamp: 2026-12-01\n---\n## Секция\nТекст.",
    ],
)
def test_parse_markdown_rejects_malformed_frontmatter(raw_markdown: str) -> None:
    with pytest.raises(ValueError):
        parse_markdown_document(raw_markdown, source="synthetic/bad.md")


def test_chunk_document_splits_oversized_section_with_overlap_and_metadata() -> None:
    long_section = (
        "Первый абзац диагностики станка S-102 описывает падение скорости подачи заготовок на линии L-A. "
        "Оператору необходимо проверить состояние приводного ремня и очистить оптический датчик наличия детали. "
        "После очистки выполняется контрольная прогонка десяти деталей с измерением геометрии. "
        "При повторном сбое на смене требуется эскалация наладчику и перевод срочного заказа на S-103."
    )
    markdown = (
        "---\n"
        "doc_id: MAN-TEST-LONG\n"
        "title: Тестовый длинный регламент\n"
        "doc_type: equipment_manuals\n"
        "machine_code: S-102\n"
        "line_code: L-A\n"
        "workshop_name: Участок А\n"
        "shift_name: null\n"
        "timestamp: 2026-12-10T09:00:00+03:00\n"
        "---\n\n"
        "# Тестовый длинный регламент\n\n"
        "## Длинная процедура\n"
        f"{long_section}\n"
    )
    doc = parse_markdown_document(markdown, source="equipment_manuals/long.md")
    chunks = chunk_document(doc, max_chunk_chars=160, overlap_chars=30)

    assert len(chunks) >= 3
    assert [chunk.chunk_id for chunk in chunks] == [
        f"MAN-TEST-LONG::sec01::{idx:02d}" for idx in range(1, len(chunks) + 1)
    ]
    for chunk in chunks:
        assert len(chunk.content) <= 160
        assert chunk.section_title == "Длинная процедура"
        assert chunk.title == "Тестовый длинный регламент"
        assert chunk.metadata == doc.metadata

    assert "оптический датчик" in chunks[1].content or "контрольная прогонка" in chunks[1].content


def test_chunk_document_preserves_intro_and_plain_body_without_h2() -> None:
    doc = RagDocument(
        doc_id="PB-PLAIN-1",
        title="Общий регламент",
        source="shop_floor_playbooks/plain.md",
        content="# Общий регламент\n\nВводная инструкция без подзаголовков H2.",
        metadata=_make_metadata(
            machine_code=None,
            line_code=None,
            workshop_name=None,
            shift_name=None,
            doc_type="shop_floor_playbooks",
        ),
    )
    chunks = chunk_document(doc)
    assert len(chunks) == 1
    assert chunks[0].section_title == ""
    assert chunks[0].content == "Вводная инструкция без подзаголовков H2."
    assert chunks[0].chunk_id == "PB-PLAIN-1::sec01::01"


def test_parse_markdown_normalizes_crlf_quotes_and_null_markers() -> None:
    raw = (
        "---\r\n"
        "doc_id: 'DOC-QUOTED'\r\n"
        'title: "Регламент с кавычками"\r\n'
        "doc_type: equipment_manuals\r\n"
        "machine_code: ~\r\n"
        "line_code: 'L-A'\r\n"
        'workshop_name: "Участок А"\r\n'
        "shift_name: null\r\n"
        "timestamp: 2026-12-10T11:00:00+03:00\r\n"
        "---\r\n\r\n"
        "# Альтернативный заголовок\r\n\r\n"
        "## Секция\r\n"
        "Текст после CRLF.\r\n"
    )
    doc = parse_markdown_document(raw, source="equipment_manuals/quoted.md")
    assert doc.doc_id == "DOC-QUOTED"
    assert doc.title == "Регламент с кавычками"
    assert doc.metadata.machine_code is None
    assert doc.metadata.line_code == "L-A"
    assert doc.metadata.workshop_name == "Участок А"
    assert doc.metadata.shift_name is None

    chunks = chunk_document(doc)
    assert len(chunks) == 2
    assert chunks[0].section_title == ""
    assert chunks[0].content == "# Альтернативный заголовок"
    assert chunks[1].section_title == "Секция"
    assert chunks[1].content == "Текст после CRLF."


def test_parse_markdown_rejects_empty_body_and_invalid_timestamp() -> None:
    empty_body = (
        "---\n"
        "doc_id: DOC-EMPTY\n"
        "title: Пустой\n"
        "doc_type: incidents_log\n"
        "timestamp: 2026-12-10T11:00:00+03:00\n"
        "---\n   \n"
    )
    with pytest.raises(ValueError, match="empty"):
        parse_markdown_document(empty_body, source="incidents_log/empty.md")

    bad_ts = (
        "---\n"
        "doc_id: DOC-BADTS\n"
        "title: Плохая дата\n"
        "doc_type: incidents_log\n"
        "timestamp: 10-12-2026\n"
        "---\n"
        "## Секция\nТекст.\n"
    )
    with pytest.raises(ValidationError):
        parse_markdown_document(bad_ts, source="incidents_log/badts.md")


def test_load_knowledge_base_errors_and_duplicate_doc_id(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    with pytest.raises(FileNotFoundError):
        load_knowledge_base(missing)

    not_dir = tmp_path / "file.md"
    not_dir.write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        load_knowledge_base(not_dir)

    dup_dir = tmp_path / "kb"
    dup_dir.mkdir()
    doc_text = (
        "---\n"
        "doc_id: DUP-1\n"
        "title: Дубликат\n"
        "doc_type: shop_floor_playbooks\n"
        "timestamp: 2026-12-10T12:00:00+03:00\n"
        "---\n"
        "## Секция\nТекст.\n"
    )
    (dup_dir / "a.md").write_text(doc_text, encoding="utf-8")
    (dup_dir / "b.md").write_text(doc_text, encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate doc_id"):
        load_knowledge_base(dup_dir)


def test_chunk_document_edge_cases_and_validation() -> None:
    doc = RagDocument(
        doc_id="DOC-EDGE",
        title="Граничные случаи",
        source="shop_floor_playbooks/edge.md",
        content="## Поток\n" + ("А" * 240),
        metadata=_make_metadata(doc_type="shop_floor_playbooks"),
    )

    with pytest.raises(ValueError, match="max_chunk_chars"):
        chunk_document(doc, max_chunk_chars=99)
    with pytest.raises(ValueError, match="overlap_chars"):
        chunk_document(doc, max_chunk_chars=120, overlap_chars=-1)
    with pytest.raises(ValueError, match="overlap_chars"):
        chunk_document(doc, max_chunk_chars=120, overlap_chars=120)

    chunks_zero_overlap = chunk_document(doc, max_chunk_chars=100, overlap_chars=0)
    assert [len(c.content) for c in chunks_zero_overlap] == [100, 100, 40]
    assert "".join(c.content for c in chunks_zero_overlap) == "А" * 240

    with pytest.raises(ValueError, match="Duplicate chunk_id"):
        chunk_documents((doc, doc))


def test_real_knowledge_base_top5_chunks_fit_tool_result_budget() -> None:
    chunks = chunk_documents(load_knowledge_base(KB_DIR))
    longest = sorted(chunks, key=lambda chunk: len(chunk.content), reverse=True)[:5]
    payload = json.dumps(
        {
            "result_id": "search_docs_budget_check",
            "status": "ok",
            "kind": "knowledge",
            "facts": [
                {
                    "fact_id": f"fact_{idx}",
                    "label": f"{chunk.title} — {chunk.section_title}",
                    "value": chunk.content,
                    "unit": "",
                    "source_ids": [chunk.doc_id],
                }
                for idx, chunk in enumerate(longest, start=1)
            ],
            "period": "",
            "notes": [],
        },
        ensure_ascii=False,
    )
    assert len(payload) < 8000
