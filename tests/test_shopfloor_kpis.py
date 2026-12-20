import json
from contextlib import closing
import sqlite3

from fastapi.testclient import TestClient
import pytest

from backend.llm.contracts import ProviderReply, ToolCall
from backend.llm.errors import TransportError
from backend.llm.settings import LLMSettings
from backend.main import create_app

UTILIZATION = "Покажи загрузку всех станков 11 декабря 2026 года в дневную смену"
QUALITY = "Топ-3 станка по доле брака"
WEEKLY = "Сравни с прошлой неделей"
ORDERS = "Только активные заказы"
SUMMARY = "Покажи сводку по сменам и линиям за 2026-12-11, дневная смена: план, выпуск, брак и простои"


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    with TestClient(create_app(watch_interval=0)) as client:
        yield client


def session(api, case="overlap"):
    result = api.post("/api/sessions", json={"dataset": case})
    assert result.status_code == 201
    return {"X-Session-Token": result.json()["session_token"]}


def ask(api, owner, text, status="ok"):
    reply = api.post("/api/query", headers=owner, json={"question": text})
    assert reply.status_code == 200
    data = reply.json()
    assert data["status"] == status, data
    assert data["data_origin"] == "synthetic_demo"
    return data


def table(api, owner, report, index=0):
    reply = api.get("/api/tables/" + report["table_ids"][index], headers=owner)
    assert reply.status_code == 200
    return reply.json()


def test_utilization_chart_and_raw_states(api):
    h = session(api)
    report = ask(api, h, UTILIZATION)
    main, states = table(api, h, report), table(api, h, report, 1)
    chart = report["publication"]["charts"][0]
    assert chart["unit"] == "%" and chart["result_id"] == main["result_id"]
    assert [p["values"] for p in chart["points"]] == [[75], [87.5], [93.75]]
    assert [(r["running_min"], r["scheduled_min"]) for r in main["rows"]] == [(360, 480), (420, 480), (450, 480)]
    assert states["source_tool"] == "demo_machine_states" and states["result_id"] in report["source_ids"]
    assert any(r["machine_code"] == "S-104" and r["state"] == "setup" for r in states["rows"])
    assert api.get("/api/tables/" + states["result_id"], headers=session(api)).status_code == 404

    h = session(api, "missing")
    report = ask(api, h, UTILIZATION, "partial")
    row = table(api, h, report)["rows"][0]
    assert row["utilization_pct"] is None and row["state_coverage_pct"] == 87.5
    assert report["publication"]["charts"][0]["points"][0]["values"] == [None]


def test_two_complete_weeks_and_weighted_quality_ranking(api):
    h = session(api)
    result = ask(api, h, QUALITY)
    ranks = table(api, h, result)["rows"]
    assert [(r["machine_code"], r["defect_qty"], r["inspected_qty"], r["defect_rate_pct"]) for r in ranks] == [
        ("S-103", 784, 22960, 3.41), ("S-104", 336, 18704, 1.8), ("S-102", 448, 27328, 1.64),
    ]
    baseline = table(api, h, result, 1)
    assert len(baseline["rows"]) == 84 and all(r["record_count"] == 8 for r in baseline["rows"])
    assert len({r["shift_name"] for r in baseline["rows"]}) == 28
    assert [p["values"] for p in result["publication"]["charts"][0]["points"]] == [[3.41], [1.8], [1.64]]
    week = ask(api, h, WEEKLY)
    assert [c["unit"] for c in week["publication"]["charts"]] == ["шт.", "%"]
    rows = table(api, h, week)["rows"]
    assert sum(r["previous_good"] for r in rows) == 33152
    assert sum(r["current_good"] for r in rows) == 34272
    assert "2026-11-23 — 2026-11-29" in week["text"] and "2026-11-30 — 2026-12-06" in week["text"]
    assert [r["defect_delta_pp"] for r in rows] == [0, -1.14, 1.09]
    followup = ask(api, h, "А теперь только ночные смены")
    assert [r["current_good"] for r in table(api, h, followup)["rows"]] == [6720, 5712, 4704]
    assert followup["trace"][0]["arguments"]["shift_type"] == "night"


def test_orders_and_combined_shift_table(api):
    h = session(api)
    orders = table(api, h, ask(api, h, ORDERS + " дневной смены"))["rows"]
    assert [r["order_code"] for r in orders] == ["Z-401", "Z-402", "Z-403", "Z-406", "Z-407"]
    assert sum(r["ordered_qty"] for r in orders) == 1800 and {r["order_status"] for r in orders} == {"active"}
    active_night = table(api, h, ask(api, h, "Покажи активные заказы ночной смены"))["rows"]
    assert len(active_night) == 6 and all(r["shift_name"].endswith("Ночь") for r in active_night)
    report = ask(api, h, SUMMARY)
    rows = {r["line_code"]: r for r in table(api, h, report)["rows"]}
    assert (rows["L-A"]["planned_qty"], rows["L-A"]["actual_qty"], rows["L-A"]["defect_qty"]) == (1880, 1536, 36)
    assert (rows["L-A"]["downtime_min"], rows["L-B"]["downtime_min"]) == (125, 20)
    assert (rows["L-A"]["active_order_count"], rows["L-B"]["active_order_qty"]) == (4, 360)
    events = table(api, h, report, 2)
    assert events["source_tool"] == "downtime_events" and len(events["rows"]) == 4
    ask(api, h, "Покажи загрузку линии L-A, дневная смена")
    scoped = ask(api, h, "Только активные заказы S-104")
    assert [r["order_code"] for r in table(api, h, scoped)["rows"]] == ["Z-407"]
    h = session(api, "missing")
    report = ask(api, h, SUMMARY, "partial")
    line = next(r for r in table(api, h, report)["rows"] if r["line_code"] == "L-A")
    assert line["planned_qty"] == 1880 and line["defect_rate_pct"] is None and line["downtime_min"] == 125


def test_assignment_question_checks_all_machines_and_preserves_filters(api):
    h = session(api)
    report = ask(api, h, "Покажи, где выпуск сильно отстаёт от плана и какой там процент брака за последние 5 смен")
    rows = table(api, h, report)["rows"]
    assert len(rows) == 15 and len({r["machine_code"] for r in rows}) == 3
    assert (rows[0]["machine_code"], rows[0]["plan_deviation_pct"], rows[0]["defect_rate_pct"]) == ("S-102", -28, 1.64)
    night = table(api, h, ask(api, h, "Покажи только ночные смены"))["rows"]
    assert len(night) == 15 and {r["shift_type"] for r in night} == {"night"}


def test_archive_telemetry_order_risk_and_zero_denominators(api):
    h = session(api)
    diagnostics = ask(api, h, "Проверь по минутам S-103 за 2026-11-16, дневная смена")
    intervals = {r["state"]: r["duration_min"] for r in table(api, h, diagnostics)["rows"]}
    assert intervals["Нет подачи"] == 60 and intervals["Сбой канала датчика"] == 10
    quality = ask(api, h, "Разбей брак по причинам S-103 2026-11-16, дневная смена")
    assert {r["defect_reason"]: r["defect_qty"] for r in table(api, h, quality)["rows"] if r["defect_qty"]} == {
        "Настройка": 9, "Поверхность": 6, "Размер": 9,
    }
    orders = ask(api, h, "Какие заказы под риском S-102 2026-11-16, ночная смена, на 06:00?")
    assert [r["late_qty"] for r in table(api, h, orders)["rows"]] == [0, 68]
    assert "5440 ₽" in orders["text"]
    zero = ask(api, h, "Покажи сводку по сменам и линиям 2026-11-15, ночная смена: план, выпуск, брак и простои")
    line = next(r for r in table(api, h, zero)["rows"] if r["line_code"] == "L-B")
    assert line["actual_qty"] == line["planned_qty"] == line["downtime_min"] == 0
    assert line["plan_deviation_pct"] is None and line["defect_rate_pct"] is None
    utilization = ask(api, h, "Загрузка станка S-104 2026-11-15, ночная смена")
    assert [(r["utilization_pct"], r["state_coverage_pct"]) for r in table(api, h, utilization)["rows"]] == [(0, 100)]


def test_scope_and_missing_week(api):
    h = session(api)
    active = api.app.state.runtime.find_session(h["X-Session-Token"])
    active.scope_ids = ("S-103",)
    result = ask(api, h, "Покажи загрузку станков L-A, дневная смена")
    assert [r["machine_code"] for r in table(api, h, result)["rows"]] == ["S-103"]
    assert not ask(api, h, "Покажи активные заказы S-104", "error")["table_ids"]
    assert [r["ordered_qty"] for r in table(api, h, ask(api, h, ORDERS + " дневной смены"))["rows"]] == [440]
    db = api.app.state.runtime.datasets["overlap"].database
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute("DELETE FROM production_metrics WHERE machine_id=2 AND recorded_at LIKE '2026-12-06T15:%'")
    result = ask(api, h, WEEKLY, "partial")
    row = table(api, h, result)["rows"][0]
    assert row["previous_good"] == 5376 and row["current_good"] is None
    assert [p["values"] for p in result["publication"]["charts"][0]["points"]] == [[5376, None]]


@pytest.mark.parametrize("online", [True, False])
def test_gigachat_route_respects_scope_and_has_local_fallback(online):
    class Provider:
        phase = 0

        def complete(self, request):
            if not online:
                raise TransportError("test")
            self.phase += 1
            if self.phase == 1:
                return ProviderReply(text='{"mode":"report"}')
            if self.phase in (2, 3):
                assert "shopfloor_metrics" in {tool.name for tool in request.tools}
                args = {"machine_code": "S-102"} if self.phase == 2 else {}
                return ProviderReply(provider="gigachat", assistant={"role": "assistant"}, calls=(
                    ToolCall(name="shopfloor_metrics", arguments=args),
                ))
            fact = json.loads(request.prompt)["facts"][0]
            return ProviderReply(text=json.dumps({
                "sections": [{"kind": "summary", "fact_ids": [fact["fact_id"]]}],
            }))

        def close(self):
            pass

    settings = LLMSettings.from_env({
        "LLM_PROVIDER": "gigachat", "GIGACHAT_CREDENTIALS": "test", "GIGACHAT_MODEL": "test",
        "LLM_AGENT_FIRST": "true",
    })
    with TestClient(create_app(settings=settings, provider=Provider(), watch_interval=0)) as client:
        h = session(client)
        result = ask(client, h, QUALITY)
        assert result["trace"][0]["tool"] == "shopfloor_metrics"
        assert result["answer_source"] == ("model" if online else "tool")
        assert "machine_code" not in result["trace"][0]["arguments"]
        assert [r["defect_rate_pct"] for r in table(client, h, result)["rows"]] == [3.41, 1.8, 1.64]
