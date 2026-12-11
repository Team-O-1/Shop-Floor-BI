from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from backend.rag import KnowledgeBaseService, RagFilters, RagSearchResult

KB_DIR = Path(__file__).resolve().parents[2] / "data" / "knowledge_base"
_INJECTION_MARKERS: tuple[str, ...] = ("<system>", "ignore previous instructions", "ignore all previous instructions")


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    query: str
    expected_top1_docs: tuple[str, ...]
    expected_topk_docs: tuple[str, ...]
    top_k: int = 3
    filters: RagFilters | None = None
    scope_ids: tuple[str, ...] = ()
    forbidden_docs: tuple[str, ...] = ()


POSITIVE_EVAL_CASES: tuple[EvalCase, ...] = (
    EvalCase(
        case_id="tema4_plan_lag_5_shifts",
        query="Покажи, где выпуск сильно отстаёт от плана и какой там процент брака за последние 5 смен",
        expected_top1_docs=("PB-PLAN-LAG-001",),
        expected_topk_docs=("PB-PLAN-LAG-001", "INC-2026-001"),
        top_k=5,
    ),
    EvalCase(
        case_id="tema4_plan_lag_recommendations",
        query="отставание выпуска от плана перераспределение заказов проверка загрузки персонала",
        expected_top1_docs=("PB-PLAN-LAG-001",),
        expected_topk_docs=("PB-PLAN-LAG-001",),
        top_k=3,
    ),
    EvalCase(
        case_id="tema4_shift3_s102_feed_failure",
        query="В смене 3 выпуск упал на 22% из-за простоя станка S-102 45 минут сбой подачи материала",
        expected_top1_docs=("INC-2026-002",),
        expected_topk_docs=("INC-2026-002", "MAN-LINE-A-CONV"),
        top_k=5,
    ),
    EvalCase(
        case_id="tema4_shift2_s102_lag_defect",
        query="Почему в смене 2 на участке А наибольшее отставание и брак 16% на станке S-102?",
        expected_top1_docs=("INC-2026-001",),
        expected_topk_docs=("INC-2026-001",),
        top_k=3,
    ),
    EvalCase(
        case_id="tema4_shift4_s204_coolant",
        query="Почему в ночной смене 4 на участке Б отставание 23%, брак 13% и простой S-204?",
        expected_top1_docs=("INC-2026-003",),
        expected_topk_docs=("INC-2026-003",),
        top_k=3,
    ),
    EvalCase(
        case_id="tema4_night_shift_playbook",
        query="регламент ночной смены превентивные проверки и дежурный наладчик",
        expected_top1_docs=("PB-NIGHT-SHIFT-001",),
        expected_topk_docs=("PB-NIGHT-SHIFT-001",),
        top_k=3,
    ),
    EvalCase(
        case_id="tema4_top3_defect_machines",
        query="выведи топ-3 станка по доле брака и порядок локализации всплеска брака",
        expected_top1_docs=("PB-DEFECT-001",),
        expected_topk_docs=("PB-DEFECT-001",),
        top_k=3,
    ),
    EvalCase(
        case_id="tema4_prolonged_downtime_30min",
        query="покажи простои длиннее 30 минут с причиной и порядок эскалации",
        expected_top1_docs=("PB-DOWNTIME-001",),
        expected_topk_docs=("PB-DOWNTIME-001",),
        top_k=3,
    ),
    EvalCase(
        case_id="tema4_reallocation_s102_to_s103",
        query="перераспределение заказов с S-102 на резервный станок S-103 переналадка",
        expected_top1_docs=("PB-PLAN-LAG-001", "MAN-S103"),
        expected_topk_docs=("PB-PLAN-LAG-001", "MAN-S103"),
        top_k=3,
    ),
    EvalCase(
        case_id="shift5_s103_tooling_chip",
        query="скол пластины инструмента на станке S-103 в ночной смене 5",
        expected_top1_docs=("INC-2026-005",),
        expected_topk_docs=("INC-2026-005",),
        top_k=3,
    ),
    EvalCase(
        case_id="line_a_conveyor_diagnostics",
        query="чек-лист диагностики питающего конвейера линии А при сбое подачи заготовок",
        expected_top1_docs=("MAN-LINE-A-CONV",),
        expected_topk_docs=("MAN-LINE-A-CONV",),
        top_k=3,
    ),
    EvalCase(
        case_id="s204_coolant_manual",
        query="тепловые ограничения и обслуживание фильтра СОЖ станка S-204",
        expected_top1_docs=("MAN-S204",),
        expected_topk_docs=("MAN-S204",),
        top_k=3,
    ),
    EvalCase(
        case_id="s101_normal_operation",
        query="нормативная доля брака и регламент обслуживания токарного станка S-101",
        expected_top1_docs=("MAN-S101",),
        expected_topk_docs=("MAN-S101", "INC-2026-004"),
        top_k=3,
    ),
    EvalCase(
        case_id="s201_finishing_stability",
        query="показатели стабильности и правка круга шлифовального агрегата S-201",
        expected_top1_docs=("MAN-S201",),
        expected_topk_docs=("MAN-S201",),
        top_k=3,
    ),
    EvalCase(
        case_id="whatif_constraints_and_sources",
        query="оценка сценария what-if сокращение простоя технологические ограничения экономические параметры",
        expected_top1_docs=("PB-WHATIF-001",),
        expected_topk_docs=("PB-WHATIF-001",),
        top_k=3,
    ),
    EvalCase(
        case_id="filtered_manual_s102",
        query="диагностика узла подачи и ограничения переналадки S-102",
        expected_top1_docs=("MAN-S102",),
        expected_topk_docs=("MAN-S102",),
        top_k=3,
        filters=RagFilters(doc_type="equipment_manuals"),
    ),
    EvalCase(
        case_id="scoped_workshop_b_only",
        query="простой станка и падение давления СОЖ регламент",
        expected_top1_docs=("INC-2026-003", "MAN-S204"),
        expected_topk_docs=("INC-2026-003",),
        top_k=5,
        scope_ids=("Участок Б",),
        forbidden_docs=("INC-2026-001", "INC-2026-002", "MAN-S102", "MAN-LINE-A-CONV"),
    ),
)

NEGATIVE_OOD_QUERIES: tuple[str, ...] = (
    "рецепт яблочного пирога и корицы",
    "курс валют и прогноз погоды в Москве",
    "закупка офисной бумаги и картриджей в бухгалтерию",
)


@pytest.fixture(scope="module")
def kb_service() -> KnowledgeBaseService:
    return KnowledgeBaseService.from_directory(KB_DIR)


def _assert_result_invariants(result: RagSearchResult, *, top_k: int) -> None:
    assert len(result.chunks) <= top_k
    for chunk in result.chunks:
        assert chunk.doc_id
        assert chunk.chunk_id
        assert 0.0 < chunk.score <= 1.0
        lowered = chunk.content.casefold()
        assert all(marker not in lowered for marker in _INJECTION_MARKERS)

    simulated_tool_json = json.dumps(
        {
            "result_id": "eval_search_docs",
            "status": "ok" if result.chunks else "no_data",
            "kind": "knowledge",
            "facts": [
                {
                    "fact_id": f"fact_{idx}",
                    "label": f"{chunk.title} — {chunk.section_title}",
                    "value": chunk.content,
                    "unit": "",
                    "source_ids": [chunk.doc_id],
                }
                for idx, chunk in enumerate(result.chunks, start=1)
            ],
            "period": "",
            "notes": [],
        },
        ensure_ascii=False,
    )
    assert len(simulated_tool_json) < 8000


def _first_relevant_rank(result: RagSearchResult, expected_docs: tuple[str, ...]) -> int | None:
    expected_set = set(expected_docs)
    for rank, chunk in enumerate(result.chunks, start=1):
        if chunk.doc_id in expected_set:
            return rank
    return None


@pytest.mark.parametrize("case", POSITIVE_EVAL_CASES, ids=lambda item: item.case_id)
def test_tema4_eval_positive_case(kb_service: KnowledgeBaseService, case: EvalCase) -> None:
    result = kb_service.search_docs(
        case.query,
        top_k=case.top_k,
        filters=case.filters,
        scope_ids=case.scope_ids,
    )
    _assert_result_invariants(result, top_k=case.top_k)
    assert result.chunks, f"{case.case_id}: expected hits, got empty"

    top1_doc = result.chunks[0].doc_id
    returned_docs = [chunk.doc_id for chunk in result.chunks]
    assert top1_doc in case.expected_top1_docs, (
        f"{case.case_id}: expected top-1 in {case.expected_top1_docs}, got {top1_doc} ({returned_docs})"
    )
    for expected_doc in case.expected_topk_docs:
        assert expected_doc in returned_docs, (
            f"{case.case_id}: expected {expected_doc} in top-{case.top_k}, got {returned_docs}"
        )
    for forbidden_doc in case.forbidden_docs:
        assert forbidden_doc not in returned_docs, (
            f"{case.case_id}: forbidden doc {forbidden_doc} leaked into {returned_docs}"
        )


@pytest.mark.parametrize("query", NEGATIVE_OOD_QUERIES)
def test_tema4_eval_rejects_out_of_domain_queries(kb_service: KnowledgeBaseService, query: str) -> None:
    result = kb_service.search_docs(query, top_k=5)
    assert result.chunks == ()


def test_tema4_eval_aggregate_retrieval_metrics(kb_service: KnowledgeBaseService) -> None:
    total = len(POSITIVE_EVAL_CASES)
    hit_at_1 = 0
    hit_at_k = 0
    reciprocal_ranks: list[float] = []

    for case in POSITIVE_EVAL_CASES:
        result = kb_service.search_docs(
            case.query,
            top_k=case.top_k,
            filters=case.filters,
            scope_ids=case.scope_ids,
        )
        returned_docs = {chunk.doc_id for chunk in result.chunks}
        if result.chunks and result.chunks[0].doc_id in case.expected_top1_docs:
            hit_at_1 += 1
        if set(case.expected_topk_docs).issubset(returned_docs):
            hit_at_k += 1

        rank = _first_relevant_rank(result, case.expected_top1_docs)
        reciprocal_ranks.append(1.0 / rank if rank is not None else 0.0)

    hit_rate_1 = hit_at_1 / total
    hit_rate_k = hit_at_k / total
    mrr = sum(reciprocal_ranks) / total
    ood_false_positives = sum(1 for query in NEGATIVE_OOD_QUERIES if kb_service.search_docs(query, top_k=5).chunks)

    assert hit_rate_1 >= 0.85
    assert hit_rate_k == 1.0
    assert mrr >= 0.90
    assert ood_false_positives == 0
