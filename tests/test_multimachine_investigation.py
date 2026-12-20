from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from backend.main import create_app
from test_shopfloor_kpis import ask, session, table


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    with TestClient(create_app(watch_interval=0)) as client:
        yield client


@pytest.mark.parametrize("machine", ["S-102", "S-103", "S-104"])
def test_all_machines_have_hourly_minute_and_order_evidence(api, machine):
    h = session(api)
    result = ask(api, h, f"Проверь по минутам {machine} 2026-11-25, ночная смена")
    source = table(api, h, result, 1)
    assert len(source["rows"]) == 480 and {r["machine_code"] for r in source["rows"]} == {machine}
    report = ask(api, h, f"Сравни варианты по заказам {machine} за 2026-11-25, ночная смена на 06:00")
    choices = table(api, h, report)
    assert choices["metadata"]["order_controls"]["machine_code"] == machine
    assert choices["metadata"]["order_controls"]["shift_type"] == "night"
    reply = ask(api, h, "Цена ожидания 30 минут")
    assert table(api, h, reply)["metadata"]["order_controls"]["machine_code"] == machine
    assert table(api, h, reply)["metadata"]["order_controls"]["as_of"] == "06:00"


def test_analog_search_uses_machine_specific_history(api):
    h = session(api)
    for machine, expected in (("S-103", "M-06"), ("S-104", "M-07")):
        reply = ask(api, h, f"Найди похожие проблемы {machine} 2026-11-25, дневная смена")
        assert [r["case_id"] for r in table(api, h, reply)["rows"]] == [expected]


def test_repair_uses_hourly_production_and_respects_as_of_and_scope(api):
    h = session(api)
    ask(api, h, "Сравни варианты по заказам S-104 за 2026-11-25, ночная смена на 06:00")
    result = ask(api, h, "Проверь эффект ремонта R-18 через 10 смен")
    assert result["trace"][0]["arguments"]["analysis"] == "repair"
    summary, evidence = table(api, h, result), table(api, h, result, 1)
    assert len(summary["rows"]) == 10 and evidence["source_tool"] == "repair_hours"
    assert {r["machine_code"] for r in evidence["rows"]} == {"S-103", "S-104"}
    assert len(evidence["rows"]) == 208
    assert all(r["production_id"] for r in evidence["rows"])
    ask(api, h, "Проверь эффект ремонта R-19 через 10 смен на 2026-11-30", "no_data")
    ask(api, h, "Проверь эффект ремонта R-20 через 3 смены")
    active = api.app.state.runtime.find_session(h["X-Session-Token"])
    active.scope_ids = ("S-103",)
    assert not ask(api, h, "Проверь эффект ремонта R-18 через 3 смены", "error")["table_ids"]


def test_background_reports_templates_and_decisions_are_machine_scoped(api):
    h = session(api)
    watch = api.app.state.watch
    watch.scan(datetime(2026, 12, 12), only="overlap")
    assert watch.health["overlap"]["errors"] == 0
    assert len(watch.archives["overlap"].summaries("", "shift", limit=500)) == 198
    feed = api.get("/api/watch?machine=S-104", headers=h).json()
    assert {row["machine"] for row in feed["shifts"]} == {"S-104"}
    assert feed["briefings"][0]["midnight_snapshot"] == "2026-12-12T00:00:00"
    assert next(r for r in feed["decisions"] if r["id"] == "R-19")["reports"][0]["horizon"] == 10
    ask(api, h, "Покажи автоотчёт S-104 за 2026-11-25, ночная смена")
    r = api.post("/api/watch/templates", headers=h, json={"name": "Линия B", "machine": "S-104", "formats": ["xlsx"]})
    assert r.status_code == 201
    assert api.get(f"/api/watch/files/{r.json()['report_id']}.xlsx", headers=h).status_code == 200
    own, other = feed["shifts"][0]["id"], api.get("/api/watch?machine=S-102", headers=h).json()["shifts"][0]["id"]
    active = api.app.state.runtime.find_session(h["X-Session-Token"])
    active.scope_ids = ("S-104",)
    assert api.get(f"/api/watch/files/{own}.docx", headers=h).status_code == 200
    assert api.get(f"/api/watch/files/{other}.docx", headers=h).status_code == 404
    assert not api.get("/api/watch", headers=h).json()["decisions"]
