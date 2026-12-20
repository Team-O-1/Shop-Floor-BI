from io import BytesIO
import json
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from backend.main import create_app
from backend.analytics.audit.review import review
from backend.llm.contracts import ProviderReply
from backend.llm.settings import LLMSettings
from backend.tools.ports import StoredResultTable


@pytest.fixture(scope="module")
def api():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_PROVIDER", "demo")
        with TestClient(create_app(watch_interval=0)) as client:
            yield client


def session(api, case="overlap", **values):
    res = api.post("/api/sessions", json=dict(dataset=case, **values))
    return {"X-Session-Token": res.json()["session_token"]}


def ask(api, headers, question):
    res = api.post("/api/query", headers=headers, json={"question": question})
    assert res.status_code == 200
    reply = res.json()
    assert reply["status"] in {"partial", "ok"}, reply["text"]
    tables = [api.get("/api/tables/"+rid, headers=headers).json() for rid in reply["table_ids"]]
    return reply, {t["source_tool"]: t for t in tables}


def test_balance_and_office_files(api):
    h = session(api)
    result, tables = ask(api, h, "Проведи аудит S-102 за 11 декабря 2026 года, дневная смена")
    row = tables["audit_shifts"]["rows"][0]
    assert (row["gap_qty"], row["quality_qty"], row["stop_qty"], row["residual_qty"]) == (280, 8, 135.42, 136.58)
    assert row["abs_error"] == 10
    kpi = tables["audit"]["rows"][0]
    assert (kpi["oee_pct"], kpi["utilization_pct"], kpi["mttr_min"]) == (60, 75, 65)
    url = "/api/reports/"+result["publication"]["id"]
    assert api.get(url+".pdf", headers=h).content.startswith(b"%PDF-")
    for ext, prefix in [("docx", "word/media/"), ("pptx", "ppt/slides/")]:
        with ZipFile(BytesIO(api.get(url+"."+ext, headers=h).content)) as z:
            assert any(n.startswith(prefix) for n in z.namelist())
    book = load_workbook(BytesIO(api.get(url+".xlsx", headers=h).content))
    assert {"Показатели", "Диаграммы", "Экономика", "Методика"} <= set(book.sheetnames)
    assert book["Экономика"]["F7"].data_type == "f"
    assert api.get(url+".pptx", headers=session(api)).status_code == 404


def test_controls_and_missing_threshold(api):
    h = session(api, "missing")
    reply, tables = ask(api, h, "Границы решения по заказам S-102 2026-12-11 на 14:00")
    assert reply["status"] == "partial"
    bands = tables["thresholds"]["rows"]
    assert min(b["lower"] for b in bands if b["service_plan"] == "Резерв") == 90
    assert bands[0]["lower"] == 0 and bands[-1]["upper"] == 150
    assert all(a["upper"]+1 == b["lower"] for a, b in zip(bands, bands[1:]))
    result, tables = ask(api, h, "Аудит за 14 дней")
    assert result["status"] == "partial"
    assert len(tables["audit_shifts"]["rows"]) == 84
    assert sum(r["shift_count"] for r in tables["audit"]["rows"]) == 83
    _, night = ask(api, h, "Только ночные смены")
    assert len(night["audit_shifts"]["rows"]) == 42


def test_schedule_and_scope(api):
    h = session(api)
    _, tables = ask(api, h, "Перераспредели заказы 2026-12-11, дневная смена, S-102 недоступен 4 часа")
    assert len(tables["schedule_plans"]["rows"]) >= 2
    for row in tables["schedule_jobs"]["rows"]:
        assert row["machine_code"] != "S-102" or row["started_at"] >= "2026-12-11T12:00:00"
    active = api.app.state.runtime.find_session(h["X-Session-Token"])
    active.scope_ids = ("S-104",)
    _, tables = ask(api, h, "Оцени риск отказа за последние 14 дней")
    assert {row["machine_code"] for row in tables["audit_hours"]["rows"]} == {"S-104"}
    assert all(row["observed_until"] is None or row["observed_until"] <= "2026-12-11T16:00:00"
               for row in tables["condition_history"]["rows"])


def test_import_and_isolation(api):
    h = session(api)
    data = Workbook()
    data.active.append(["Станок", "Дата", "Смена", "План", "Годные", "Брак"])
    data.active.append(["S-102", "11.12.2026", "День", 1000, 720, 12])
    stream = BytesIO()
    data.save(stream)
    preview = api.post("/api/imports/preview", content=stream.getvalue(), headers=h).json()
    mapping = {"id": preview["id"], "columns": preview["columns"]}
    assert api.post("/api/imports/confirm", json=mapping, headers=session(api)).status_code == 422
    assert api.post("/api/imports/confirm", json=mapping, headers=h).status_code == 200
    report, tables = ask(api, h, "Сверь импорт")
    assert report["data_origin"] == "uploaded"
    assert tables["import_summary"]["rows"][0]["defect_rate_pct"] == 1.64


def test_snapshot_scoped_to_workspace(api):
    h = session(api, workspace="a"*64)
    reply, _ = ask(api, h, "Аудит за 7 дней")
    saved = api.post("/api/workspace/versions", headers=h, json={"report": reply["publication"]["id"]})
    uid = saved.json()["id"]
    path = "/api/watch/reports/version-"+uid+"/open"
    other = session(api, workspace="b"*64)
    assert api.post(path, headers=other).status_code == 404
    assert api.post(path, headers=session(api, workspace="a"*64)).json()["text"] == reply["text"]
    remove = f"/api/workspace/versions/{uid}/remove"
    assert api.post(remove, headers=other).status_code == 404
    assert api.post(path, headers=h).status_code == 200
    assert api.post(remove, headers=h).json() == {"id": uid}
    assert api.post(path, headers=h).status_code == 404
    assert api.post(remove, headers=h).status_code == 404
    assert all(v["id"] != uid for v in api.get("/api/workspace", headers=h).json()["versions"])


def test_independent_review_detects_discrepancy():
    t = StoredResultTable(result_id="fake", source_tool="order_allocation", rows=(
        dict(ordered_qty=90, on_time=40, late_qty=50, penalty=5000, penalty_rate=200),
    ))
    _, errors = review([t])
    assert len(errors) == 1 and "Штраф" in errors[0]


def test_forecast_spreadsheet_retains_chat_scenario(api):
    headers = session(api)
    ask(api, headers, "Прогноз до конца смены S-102 2026-12-11, дневная, на 14:00")
    response, _ = ask(api, headers, "А если темп составит 130 шт/ч?")
    url = "/api/reports/" + response["publication"]["id"] + ".xlsx"
    workbook = load_workbook(BytesIO(api.get(url, headers=headers).content), data_only=True)
    assert [workbook["Сценарий"][cell].value for cell in ("B6", "B7", "B8")] == [130, 740, 260]


def test_audit_uses_planner_and_composes_grounded_answer():
    class Planner:
        calls = []

        def complete(self, request):
            payload = json.loads(request.prompt)
            self.calls.append(payload)
            if "priority" in request.output_schema["properties"]:
                return ProviderReply(text='{"priority":"reliability","additional":["forecast"]}')
            forecast = next(f for f in payload["facts"] if f["label"] == "Прогноз до закрытия худшей смены")
            return ProviderReply(text=json.dumps({
                "sections": [{"kind": "summary", "fact_ids": [forecast["fact_id"]]}],
            }))

        def close(self):
            pass

    model = Planner()
    settings = LLMSettings.from_env({
        "LLM_PROVIDER": "gigachat", "GIGACHAT_CREDENTIALS": "test",
        "GIGACHAT_MODEL": "test", "LLM_AGENT_FIRST": "true",
    })
    with TestClient(create_app(settings=settings, provider=model, watch_interval=0)) as client:
        reply, tables = ask(client, session(client), "Проведи аудит S-102 2026-12-11, дневная смена")
        assert reply["engine"] == "gigachat" and reply["answer_source"] == "model"
        assert "710" in reply["text"] and "136.58" in reply["text"]
        assert tables["analyze_production"]["rows"][0]["projected_qty"] == 710
        assert len(model.calls) == 2
