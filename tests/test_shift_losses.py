"""Golden chat requests. Every number is checked against session-owned tables."""
from contextlib import closing
import sqlite3

from fastapi.testclient import TestClient
import pytest

from backend.analytics.calculations import aggregate_metric
from backend.llm.contracts import ProviderReply, ToolCall
from backend.llm.errors import TransportError
from backend.llm.settings import LLMSettings
from backend.analytics.shifts.losses import reconcile_hour
from backend.main import create_app
from backend.tools.base import ToolDependencyError


@pytest.fixture(scope="module")
def api():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_PROVIDER", "demo")
        with TestClient(create_app()) as client:
            yield client


def session(api, case="overlap"):
    token = api.post("/api/sessions", json={"dataset": case}).json()["session_token"]
    return {"X-Session-Token": token}


def ask(api, headers, question, status="ok"):
    result = api.post("/api/query", headers=headers, json={"question": question})
    assert result.status_code == 200
    report = result.json()
    assert report["data_origin"] == "synthetic_demo"
    assert report["status"] == status, report["text"]
    tables = {}
    for rid in report["table_ids"]:
        table = api.get("/api/tables/" + rid, headers=headers).json()
        assert table["metadata"]["dataset"] == report["dataset"]
        tables[table["source_tool"]] = table
    return report, tables


@pytest.mark.parametrize("question", [
    "Куда ушли 280 штук?",
    "Весь недовыпуск из-за простоя? Что проверить первым?",
    "Разложи потери S-102 по часам в дневную смену 2026-12-11",
    "Найди худшую смену S-102 за последние пять смен и разложи потери по часам",
])
def test_one_question_to_raw_row(api, question):
    headers = session(api)
    report, tables = ask(api, headers, question)
    ledger = tables["reconcile_losses"]
    assert ledger["result_id"] in report["source_ids"]
    assert {tables[t]["result_id"] for t in ("get_shift_hours", "get_downtime_events")} == set(
        ledger["metadata"]["source_result_ids"])
    assert "недостаточно" in report["text"]
    if "пять" in question:
        assert len(tables["get_production_metrics"]["rows"]) == 5
        assert "-28 %" in report["text"]
    summary = ledger["metadata"]["summary"]
    assert (summary["gap_qty"], summary["quality_qty"], summary["stop_qty"], summary["residual_qty"]) == (
        280, 8, 135.42, 136.58)
    assert (summary["defect_qty"], summary["defect_rate_pct"]) == (12, 1.64)
    assert "11:00–12:00" in summary["next_step"]
    assert "83,33" in summary["next_step"]
    assert [r["shift_name"] for r in ledger["metadata"]["peers"]] == [
        "2026-12-10 День", "2026-12-09 День", "2026-12-08 День",
    ]
    assert "-240" in ledger["metadata"]["baseline"]
    for row, source in zip(ledger["rows"], tables["get_shift_hours"]["rows"], strict=True):
        assert row["production_id"] == source["production_id"]
        assert row["gap_qty"] == pytest.approx(
            row["stop_qty"] + row["quality_qty"] + row["residual_qty"] - row["surplus_qty"])
    assert ledger["rows"][3]["event_ids"] == [1]
    assert api.get("/api/tables/" + ledger["result_id"], headers=session(api)).status_code == 404


def test_wrong_hypothesis_alternative_and_drilldown(api):
    headers = session(api, "late")
    report, tables = ask(api, headers, "Весь недовыпуск из-за простоя?")
    assert "после окна" in report["text"]
    assert tables["diagnose_anomalies"]["rows"][0]["overlap_min"] == 0
    assert tables["get_window_quality"]["rows"][0]["defect_qty"] == 96
    ledger = tables["reconcile_losses"]
    summary = ledger["metadata"]["summary"]
    assert (summary["quality_qty"], summary["stop_qty"], summary["residual_qty"]) == (104, 16, 160)
    assert ledger["rows"][4]["capacity_conflict"] is True
    assert summary["stop_only_qty"] == 20
    assert "калибровка" in summary["next_step"]
    report, _ = ask(api, headers, "Разбей брак по причинам", "partial")
    assert "калибровка — 96" in report["text"] and "не указана — 12" in report["text"]
    report, tables = ask(api, headers, "Покажи простои дольше 30 минут")
    assert list(tables) == ["get_downtime_events"]
    assert tables["get_downtime_events"]["rows"][0]["duration_min"] == 65
    assert report["trace"][0]["arguments"]["min_duration_min"] == 31
    ask(api, headers, "Покажи простои дольше 65 минут", "no_data")


def test_missing_hour_is_not_zero(api):
    headers = session(api, "missing")
    report, tables = ask(api, headers, "Куда ушли 280 штук?", "partial")
    ledger = tables["reconcile_losses"]
    assert ledger["rows"][3]["residual_qty"] is None
    summary = ledger["metadata"]["summary"]
    assert summary["shift_gap_qty"] is None
    assert (summary["gap_min"], summary["gap_max"], summary["missing_capacity"]) == (130, 280, 150)
    assert "от 130 до 280 шт." in report["text"]
    assert (summary["planned_qty"], summary["actual_qty"], summary["gap_qty"]) == (875, 720, 155)
    assert summary["missing"] == ["11:00–12:00"]
    assert "Итог смены неизвестен" in report["text"]
    _, tables = ask(api, headers, "Сравни ночную и дневную смены", "partial")
    assert "compare_periods" not in tables


def test_switch_context_and_compare(api):
    headers = session(api)
    ask(api, headers, "Покажи план и факт за последние пять смен")
    ask(api, headers, "Только ночные")
    _, tables = ask(api, headers, "Разбери худшую")
    assert tables["reconcile_losses"]["period"] == "2026-12-11 Ночь"
    _, tables = ask(api, headers, "А за 2026-12-10?")
    assert tables["reconcile_losses"]["period"] == "2026-12-10 Ночь"
    _, tables = ask(api, headers, "Какой час проверить первым?")
    assert tables["reconcile_losses"]["metadata"]["summary"]["gap_qty"] == 40
    ask(api, headers, "Какой был выпуск вчера?", "clarification")
    _, tables = ask(api, headers, "Сравни ночную и дневную смены 2026-12-11")
    assert tables["compare_periods"]["rows"][0]["delta"] == -240
    report, _ = ask(api, headers, "Сравни выпуск S-102 и S-103")
    assert "S-103" in report["text"] and "-144 шт." in report["text"]
    ask(api, headers, "Разложи потери S-999", "no_data")
    report, _ = ask(api, headers, "Недовыпуск из-за нехватки сырья?", "partial")
    assert "материал" in report["text"]


def test_journal_failure_and_scopes(api, monkeypatch):
    headers = session(api)
    runtime = api.app.state.runtime
    db = runtime.datasets["overlap"].database
    execute = db.execute_query

    def fail_journal(*args, **kwargs):
        if "downtime_events" in kwargs["allowed_tables"]:
            raise ToolDependencyError()
        return execute(*args, **kwargs)

    monkeypatch.setattr(db, "execute_query", fail_journal)
    _, tables = ask(api, headers, "Разложи потери", "partial")
    summary = tables["reconcile_losses"]["metadata"]["summary"]
    assert summary["gap_qty"] == 280 and summary["stop_qty"] is None and summary["residual_qty"] is None
    active = runtime.find_session(headers["X-Session-Token"])
    active.scope_ids = ("S-999",)
    assert api.get("/api/sources/demo_s102_inspection_overlap", headers=headers).status_code == 404
    assert api.get("/api/tables/" + tables["reconcile_losses"]["result_id"], headers=headers).status_code == 404
    report, tables = ask(api, headers, "Разложи потери S-102", "error")
    assert not tables and not report["facts"]


def test_overlap_midnight_surplus_and_weighted_rates():
    hour = dict(starts_at="2026-12-10T23:30:00", ends_at="2026-12-11T00:30:00", planned_qty=120,
                actual_qty=20, defect_qty=15, production_id=1)
    events = (
        dict(event_id=1, started_at="2026-12-10T20:20:00Z", ended_at="2026-12-10T20:55:00Z"),
        dict(event_id=2, started_at="2026-12-10T23:45:00", ended_at="2026-12-11T00:05:00"),
        dict(event_id=3, started_at=hour["ends_at"], ended_at="2026-12-11T01:00:00"),
    )
    row = reconcile_hour(hour, events)
    assert (row["event_ids"], row["stopped_min"], row["stop_qty"], row["residual_qty"]) == ([1, 2], 35, 70, 15)
    surplus = reconcile_hour(dict(hour, actual_qty=135), events)
    assert (surplus["gap_qty"], surplus["surplus_qty"], surplus["quality_qty"], surplus["stop_qty"]) == (-15, 15, 0, 0)
    assert aggregate_metric([dict(actual_qty=0, defect_qty=1), dict(actual_qty=99, defect_qty=0)],
                            "defect_rate_pct") == 1
    assert aggregate_metric([dict(actual_qty=0, defect_qty=0)] * 2, "defect_rate_pct") is None


def test_short_shift_with_midnight_and_late_event(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    with TestClient(create_app()) as client:
        db = client.app.state.runtime.datasets["late"].database
        with closing(sqlite3.connect(db.path)) as conn, conn:
            conn.execute("UPDATE shifts SET start_time='2026-12-10T23:00:00', end_time='2026-12-11T02:00:00', "
                         "shift_name='2026-12-10 Ночь', shift_type='night' WHERE shift_id=12")
            conn.execute("DELETE FROM demo_hourly_plan WHERE shift_id IN (9,11,12)")
            conn.execute("DELETE FROM production_metrics WHERE shift_id IN (9,11,12)")
            for n, good in enumerate([0, 0, 120]):
                start = f"2026-12-11T0{n-1}:00:00" if n else "2026-12-10T23:00:00"
                end = f"2026-12-11T0{n}:00:00"
                conn.execute("INSERT INTO demo_hourly_plan VALUES(1,12,?,?,125,'P-1','серия')", (start, end))
                conn.execute("INSERT INTO production_metrics(recorded_at,shift_id,machine_id,planned_qty,"
                             "actual_qty,defect_qty) VALUES(?,12,1,125,?,2)", (start, good))
            conn.execute("UPDATE downtime_events SET started_at='2026-12-11T01:00:00', "
                         "ended_at='2026-12-11T01:05:00', duration_min=5")
            conn.execute("UPDATE shifts SET shift_name='earlier' WHERE shift_id=9")
        _, tables = ask(client, session(client, "late"), "Разложи потери в ночную смену 2026-12-10")
        assert tables["get_window_quality"]["rows"][0]["defect_qty"] == 4
        assert tables["diagnose_anomalies"]["rows"][0]["loss_window"] == "23:00–01:00"
        assert not tables["reconcile_losses"]["metadata"]["peers"]


@pytest.mark.parametrize("online", [True, False])
def test_model_path_or_safe_fallback(online):
    class Provider:
        calls = 0

        def complete(self, request):
            self.calls += 1
            if not online:
                raise TransportError("test")
            assert [t.name for t in request.tools] == ["investigate_shift"]
            return ProviderReply(provider="gigachat", assistant={"role": "assistant"}, calls=(
                ToolCall(name="investigate_shift", arguments={"machine_code": "S-102", "shift_type": "day"}),
            ))

        def close(self):
            pass

    provider = Provider()
    settings = LLMSettings.from_env({"LLM_PROVIDER": "gigachat", "GIGACHAT_CREDENTIALS": "test", "LLM_MODEL": "test"})
    with TestClient(create_app(settings=settings, provider=provider)) as client:
        report, tables = ask(client, session(client), "Почему S-102 отстал от плана в дневную смену 2026-12-11?",
                             "ok" if online else "partial")
        assert provider.calls == 1
        assert report["engine"] == ("gigachat" if online else "demo")
        assert tables["reconcile_losses"]["metadata"]["summary"]["residual_qty"] == 136.58


def test_both_report_sections_are_retained(api):
    report, tables = ask(api, session(api, "late"), "Простои дольше 30 минут и разбей брак по причинам", "partial")
    assert set(tables) == {"get_production_metrics", "get_downtime_events"}
    assert "65 мин" in report["text"] and "калибровка — 96" in report["text"]


def test_overlapping_events_use_union_on_chart_and_in_balance(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    with TestClient(create_app()) as client:
        db = client.app.state.runtime.datasets["overlap"].database
        with closing(sqlite3.connect(db.path)) as conn, conn:
            conn.execute("INSERT INTO downtime_events VALUES(2,1,1,12,'2026-12-11T11:00:00',"
                         "'2026-12-11T11:30:00',30,'Проверка',NULL)")
        _, tables = ask(client, session(client), "Куда ушли 280 штук?")
        assert tables["diagnose_anomalies"]["rows"][0]["overlap_min"] == 75
        summary = tables["reconcile_losses"]["metadata"]["summary"]
        assert (summary["journal_min"], summary["stop_qty"], summary["residual_qty"]) == (75, 156.25, 115.75)
