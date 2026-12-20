import pytest

from backend.api.schemas import QueryResponse
from backend.llm.contracts import ProviderRequest, TraceEvent
from backend.llm.errors import TransportError
from scripts.benchmark import MeasuredProvider, latency, score_turn
from scripts.benchmark_cases import Turn, Value


def test_score_separates_missing_and_null_and_requires_the_correct_row():
    report = QueryResponse(
        status="partial", text="Покрытие 87,5 %. Данных за час нет.", facts=(), source_ids=(),
        table_ids=("table",), notes=(), engine="demo", dataset="missing",
        trace=(TraceEvent(tool="metrics", status="incomplete"),),
    )
    turn = Turn("Проверь загрузку", "partial", (
        Value("metrics", "load", None, ("machine", "S-102")),
        Value("metrics", "unknown", None, ("machine", "S-102")),
        Value("metrics", "load", 0, ("machine", "S-102")),
        Value("metrics", "load", None, ("machine", "S-103")),
    ), tools=("metrics", "diagnose"), answer=(r"87\.5\s*%", r"100\s*%"))
    tables = [{"source_tool": "metrics", "rows": [{"machine": "S-102", "load": None}]}]
    checks = score_turn(turn, report, tables)
    assert [c.passed for c in checks if c.kind == "value"] == [True, False, False, False]
    assert [c.passed for c in checks if c.kind == "tool"] == [True, False]
    assert [c.passed for c in checks if c.kind == "text"] == [True, False]
    assert checks[0].passed


def test_failed_query_is_not_scored_as_successful_abstention():
    checks = score_turn(Turn("Какой был выпуск?", "clarification", no_tables=True), None, [])
    assert not any(check.passed for check in checks)


def test_model_outage_is_counted_as_an_attempt_without_a_reply():
    provider = MeasuredProvider(None)
    request = ProviderRequest(system="test", prompt="test", output_schema={"properties": {"action": {}}})
    with pytest.raises(TransportError):
        provider.complete(request)
    usage = provider.usage.to_dict()
    assert usage["attempts"] == usage["decision_attempts"] == 1
    assert usage["replies"] == usage["decision_replies"] == usage["replies_with_usage"] == 0
    assert usage["errors"] == {"TransportError": 1}


def test_latency_nearest_rank_for_small_samples():
    assert latency(list(range(20, 0, -1))) == {"n": 20, "p50_ms": 10.5, "p95_ms": 19}
    assert latency([])["p95_ms"] is None
