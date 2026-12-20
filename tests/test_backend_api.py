import json

from fastapi.testclient import TestClient
import pytest

from backend.llm.contracts import Checkpoint, Intent, ProviderReply, ToolCall, ToolContext
from backend.llm.errors import TransportError
from backend.llm.settings import LLMSettings
from backend.main import create_app
from backend.storage import SqliteResultStore
from backend.tools.ports import StoredResultTable


@pytest.mark.parametrize("online", [True, False])
def test_agent_first_uses_native_tool_and_composes_answer_for_forecast(online):
    class GigaChatStub:
        calls = 0

        def complete(self, request):
            self.calls += 1
            if not online:
                raise TransportError("test")
            phase = self.calls % 3
            if phase == 1:
                assert "mode" in request.output_schema["properties"]
                prompt = json.loads(request.prompt)
                if self.calls == 7:
                    assert prompt["question"].startswith("Почему S-102")
                    return ProviderReply(text='{"mode":"diagnose"}')
                if self.calls > 1:
                    assert "14:00" in prompt["dialogue_context"]
                    return ProviderReply(text='{"mode":"clarify","question":"Укажи время среза"}')
                return ProviderReply(text='{"mode":"report"}')
            if phase == 2:
                assert {"analyze_production", "search_docs", "get_production_metrics"} <= {
                    tool.name for tool in request.tools
                }
                if self.calls == 8:
                    call = ToolCall(name="investigate_shift", arguments={})
                else:
                    call = ToolCall(name="analyze_production", arguments={"analysis": "forecast"})
            else:
                assert "sections" in request.output_schema["properties"]
                fact = json.loads(request.prompt)["facts"][0]
                return ProviderReply(text=json.dumps({
                    "sections": [{"kind": "summary", "fact_ids": [fact["fact_id"]]}],
                }))
            return ProviderReply(provider="gigachat", assistant={"role": "assistant"}, calls=(call,))

        def close(self):
            pass

    provider = GigaChatStub()
    settings = LLMSettings.from_env({
        "LLM_PROVIDER": "gigachat", "GIGACHAT_CREDENTIALS": "test", "GIGACHAT_MODEL": "test",
        "LLM_AGENT_FIRST": "true",
    })
    with TestClient(create_app(settings=settings, provider=provider, watch_interval=0)) as client:
        headers = session(client)
        question = {"question": "Прогноз выпуска S-102 до конца дневной смены на 14:00"}
        report = client.post("/api/query", headers=headers, json=question).json()
        if not online:
            assert report["engine"] == "demo" and report["answer_source"] == "tool"
            assert report["status"] == "ok" and "710 из 1000" in report["text"]
            return
        assert report["engine"] == "gigachat"
        assert report["status"] == "ok" and report["answer_source"] == "model"
        assert "**Результат**" in report["text"]
        assert "710 из 1000" in report["text"]
        assert report["trace"][0]["tool"] == "analyze_production"
        assert report["publication"]["charts"][0]["title"] == "Выпуск к концу смены"
        saved = client.post("/api/query", headers=headers, json={"question": "Теперь в Excel и Word"}).json()
        assert saved["table_ids"] == report["table_ids"] and provider.calls == 3
        follow = client.post("/api/query", headers=headers, json={"question": "А если темп составит 130 шт/ч?"}).json()
        assert follow["status"] == "ok" and "740 шт." in follow["text"] and provider.calls == 6
        assert "При заданном темпе дефицит 260 шт." in follow["text"]
        assert follow["trace"][0]["arguments"]["as_of"] == "14:00"
        period = {"question": "используй период среза с 10.11.2026 до 20.12.2026"}
        invalid = client.post("/api/query", headers=headers, json=period).json()
        assert invalid["status"] == "clarification" and not invalid["table_ids"]
        assert "один день и один час среза" in invalid["text"] and provider.calls == 6
        active = client.app.state.runtime.find_session(headers["X-Session-Token"])
        active.checkpoint = Checkpoint(
            context=active.context(), original_question="А если темп составит 130 шт/ч?",
            intent=Intent(mode="clarify"), pending_question="Какой срез для заказов?",
        )
        investigation = {"question": "Почему S-102 отстал от плана в дневную смену 2026-12-11? "
                                     "Проверь, объясняет ли простой весь недовыпуск."}
        reply = client.post("/api/query", headers=headers, json=investigation).json()
        assert reply["status"] == "ok" and reply["answer_source"] == "model"
        assert reply["trace"][0]["tool"] == "investigate_shift"
        assert all(chart["title"] != "Выпуск к концу смены" for chart in reply["publication"]["charts"])


def test_agent_first_completes_compound_questions_and_recovers_known_calculations():
    class UnavailableModel:
        def complete(self, request):
            raise TransportError("test")

        def close(self):
            pass

    settings = LLMSettings.from_env({
        "LLM_PROVIDER": "gigachat", "GIGACHAT_CREDENTIALS": "test", "GIGACHAT_MODEL": "test",
        "LLM_AGENT_FIRST": "true",
    })
    with TestClient(create_app(settings=settings, provider=UnavailableModel(), watch_interval=0)) as client:
        h = session(client)

        def ask(question, status="ok"):
            result = client.post("/api/query", headers=h, json={"question": question}).json()
            assert result["status"] == status, result["text"]
            return result

        ranked = ask("Найди худшую дневную смену S-102 за последние пять смен. "
                     "Сравни её с тремя сопоставимыми сменами и покажи, какой час я должен проверить первым.")
        assert all(t in ranked["text"] for t in ("720 шт.", "960 шт.", "83,33 шт.", "11:00–12:00"))
        assert {"get_production_metrics", "investigate_shift", "reconcile_losses"} <= {
            step["tool"] for step in ranked["trace"]
        }
        ask("Проверь эффект ремонта R-17 через 10 смен за 2026-12-11", "clarification")
        repair = ask("без фильтрации по сменам")
        assert "5.8" in repair["text"] and "Улучшение исчезло" in repair["text"]
        assert repair["trace"][0]["arguments"]["horizon"] == 10
        assert repair["answer_source"] == "tool"

        orders = ask("На 14:00 по заказам S-102 за 11 декабря сравни текущий план, склад, резервный станок "
                     "и оба ресурса вместе. Как дешевле выполнить все сроки, сколько изделий нужно от каждого "
                     "ресурса и сколько стоит подождать 30 минут?")
        assert all(t in orders["text"] for t in ("15400 ₽", "1600 ₽", "120 шт.", "170 шт.", "минимум 20 шт."))
        now = next(t for ref in orders["table_ids"] if (t := table(client, h, ref))["source_tool"] == "choices_now")
        assert [row["total_cost"] for row in now["rows"]] == [15400, 16200, 20000, 34800]
        h = session(client, "late")
        late = ask("Мастер считает, что весь недовыпуск вызван простоем. Проверь его версию по порядку событий "
                   "и разбивке брака. Какую альтернативу проверить первой?", "partial")
        assert "калибровка — 96" in late["text"] and "после окна" in late["text"]
        h = session(client, "missing")
        missing = ask("На 14:00 оцени риск срыва заказов S-102. Как меняется оценка в зависимости от выпуска "
                      "в пропущенный час?", "partial")
        assert all(t in missing["text"] for t in ("70 до 520", "140 до 348", "115 шт/ч"))


def test_model_composes_archive_analysis_and_export_reuses_it():
    class Composer:
        calls = 0

        def complete(self, request):
            self.calls += 1
            facts = json.loads(request.prompt)["facts"]
            return ProviderReply(text=json.dumps({
                "sections": [{"kind": "summary", "fact_ids": [facts[0]["fact_id"]]}],
            }))

        def close(self):
            pass

    settings = LLMSettings.from_env({
        "LLM_PROVIDER": "gigachat", "GIGACHAT_CREDENTIALS": "test",
        "GIGACHAT_MODEL": "test", "LLM_AGENT_FIRST": "true",
    })
    model = Composer()
    with TestClient(create_app(settings=settings, provider=model, watch_interval=0)) as client:
        headers = session(client)
        query = "/api/query"
        report = client.post(query, headers=headers, json={"question": "Найди похожие проблемы и меры"}).json()
        assert report["status"] == "ok" and report["engine"] == "gigachat" and report["answer_source"] == "model"
        assert "M-01" in report["text"] and report["publication"]["charts"]
        exported = client.post(query, headers=headers, json={"question": "Теперь в Excel и Word"}).json()
        assert model.calls == 1 and exported["table_ids"] == report["table_ids"]
        assert exported["publication"]["formats"] == ["xlsx", "docx"]


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    with TestClient(create_app()) as client:
        yield client


def session(client, case="overlap"):
    response = client.post("/api/sessions", json={"dataset": case})
    assert response.status_code == 201
    return {"X-Session-Token": response.json()["session_token"]}


def table(client, headers, result_id):
    response = client.get(f"/api/tables/{result_id}", headers=headers)
    assert response.status_code == 200
    return response.json()


def investigate(client, headers, **params):
    response = client.post("/api/investigations", json=params, headers=headers)
    assert response.status_code == 200
    return response.json()


def results_from(client, headers, result, tool_name):
    return [table(client, headers, rid) for rid in result["table_ids"] if rid.startswith(tool_name + "_")]


@pytest.mark.parametrize(("case", "overlap", "coverage", "status"), [
    ("overlap", 65, 8, "ok"),
    ("late", 0, 8, "ok"),
    ("missing", None, 7, "partial"),
])
def test_investigations_crosscheck_timeline_and_sources(api, case, overlap, coverage, status):
    headers = session(api, case)
    report = investigate(api, headers)
    assert report["status"] == status, report
    assert report["data_origin"] == "synthetic_demo"
    hours, = results_from(api, headers, report, "get_shift_hours")
    assert len(hours["rows"]) == 8
    assert hours["metadata"]["hours_received"] == coverage
    assert hours["metadata"]["timezone"] == "Europe/Moscow"
    final_diagnosis = results_from(api, headers, report, "diagnose_anomalies")[-1]["rows"][0]
    assert final_diagnosis["planned_qty"] == 1000
    assert final_diagnosis["actual_qty"] == 720
    assert final_diagnosis["plan_deviation_pct"] == (-28 if coverage == 8 else None)
    assert final_diagnosis.get("overlap_min") == overlap

    if case == "overlap":
        doc = next(value for value in report["source_ids"] if value.startswith("demo_s102_inspection_"))
        source = api.get(f"/api/sources/{doc}", headers=headers).json()
        assert source["source"] == "downtime_events:1"
        assert source["relation"] == "current_event"
        historic = api.get("/api/sources/INC-2026-001", headers=headers).json()
        assert historic["relation"] == "historical_analogue"
    elif case == "late":
        quality, = results_from(api, headers, report, "get_window_quality")
        assert quality["rows"][0]["defect_qty"] == 96
        assert quality["rows"][0]["outside_defect_rate_pct"] == 1.64
        assert final_diagnosis["defect_qty"] == 96
    else:
        assert hours["rows"][3]["actual_qty"] is None
        assert "11:00" in final_diagnosis["finding"]


def test_scenario_recalculation_and_unknown_economics(api):
    headers = session(api)
    base = investigate(api, headers, recovery_minutes=60)
    constrained = investigate(api, headers, recovery_minutes=60, downstream_capacity_qty=30)
    incomplete = investigate(api, headers, recovery_minutes=90, margin_per_unit=None)

    def row(result):
        return results_from(api, headers, result, "run_what_if_scenario")[0]["rows"][0]

    assert row(base)["potential_qty"] == 60 and row(base)["shipped_qty"] == 40
    assert row(base)["profit_delta"] == 1000 and row(base)["break_even_qty"] == 34
    assert row(constrained)["profit_delta"] == -500 and row(constrained)["limiting_factor"] == "следующий участок"
    assert incomplete["status"] == "partial"
    assert row(incomplete)["recovered_minutes"] == 65 and row(incomplete)["profit_delta"] is None


def test_calculate_and_compare_tables_in_the_same_session(api):
    headers = session(api)
    daily = investigate(api, headers, shift_type="day")
    nightly = investigate(api, headers, shift_type="night")
    day, = results_from(api, headers, daily, "get_shift_hours")
    night, = results_from(api, headers, nightly, "get_shift_hours")
    comparison = api.post("/api/calculations", headers=headers, json={
        "name": "compare_periods",
        "arguments": {"result_ids": [night["result_id"], day["result_id"]], "metrics": ["actual_qty"]},
    }).json()
    assert comparison["status"] == "ok", comparison
    compared = table(api, headers, comparison["result_id"])
    row, = compared["rows"]
    assert (row["baseline"], row["current"], row["delta"], row["relative_change_pct"]) == (960, 720, -240, -25)
    summary = api.post("/api/calculations", headers=headers, json={
        "name": "calculate_table", "arguments": {"result_ids": [day["result_id"]]},
    }).json()
    assert summary["status"] == "ok"
    assert table(api, headers, summary["result_id"])["rows"][0]["plan_deviation_pct"] == -28

    empty_denominator = api.post("/api/calculations", headers=headers, json={
        "name": "get_production_metrics", "arguments": {
            "machine_code": "S-102", "start_at": "2026-12-11T10:00:00", "end_at": "2026-12-11T12:00:00",
            "group_by": [],
        },
    }).json()
    ratio = api.post("/api/calculations", headers=headers, json={
        "name": "calculate_table", "arguments": {
            "result_ids": [empty_denominator["result_id"]], "operation": "ratio",
            "numerator_column": "planned_qty", "denominator_column": "actual_qty",
        },
    }).json()
    assert ratio["status"] == "incomplete"
    row, = table(api, headers, ratio["result_id"])["rows"]
    assert row == {"numerator": 250, "denominator": 0, "ratio": None}


def test_followup_last_five_shifts_and_table_isolation(api):
    headers = session(api)
    five = api.post(
        "/api/query", headers=headers, json={"question": "Покажи выпуск S-102 за последние пять смен"},
    ).json()
    result_id, = five["table_ids"]
    assert len({row["shift_name"] for row in table(api, headers, result_id)["rows"]}) == 5
    assert api.get(f"/api/tables/{result_id}", headers=session(api)).status_code == 404

    query = api.post("/api/query", headers=headers, json={"question": "Дневная смена за 2026-12-10"}).json()
    assert query["status"] == "ok"
    followup = api.post("/api/query", headers=headers, json={"question": "Только ночные"}).json()
    hours, = results_from(api, headers, followup, "get_shift_hours")
    assert hours["period"] == "2026-12-10 Ночь"


def test_recent_shifts_report_uses_the_requested_period_with_gigachat_configured():
    class UnavailableProvider:
        def complete(self, request):
            pytest.fail("Запрос известных производственных показателей не требует вызова модели")

        def close(self):
            pass

    settings = LLMSettings.from_env({"LLM_PROVIDER": "gigachat", "GIGACHAT_CREDENTIALS": "test", "LLM_MODEL": "test"})
    with TestClient(create_app(settings=settings, provider=UnavailableProvider())) as api:
        headers = session(api)
        investigate(api, headers, recovery_minutes=60)
        report = api.post("/api/query", headers=headers, json={
            "question": "Покажи, где выпуск сильно отстаёт от плана и какой там процент брака за последние 5 смен",
        }).json()
        assert report["status"] == "ok", report
        assert len(report["trace"]) == 1
        assert "-28 %" in report["text"]
        assert "1,64 %" in report["text"]
        detail, = results_from(api, headers, report, "get_production_metrics")
        rows = detail["rows"]
        assert len(rows) == 15
        assert {r["machine_code"] for r in rows} == {"S-102", "S-103", "S-104"}
        assert {r["shift_name"] for r in rows} == {
            "2026-12-11 День", "2026-12-11 Ночь", "2026-12-10 День", "2026-12-10 Ночь", "2026-12-09 День",
        }
        assert rows[0]["shift_name"] == "2026-12-11 День"
        assert rows[0]["actual_qty"] == 720 and rows[0]["planned_qty"] == 1000

        followup = api.post("/api/query", headers=headers, json={"question": "Только ночные смены"}).json()
        assert followup["status"] == "ok", followup
        detail, = results_from(api, headers, followup, "get_production_metrics")
        assert len(detail["rows"]) == 15
        assert all(r["shift_name"].endswith("Ночь") for r in detail["rows"])


def test_recent_shifts_report_discloses_missing_hours_and_excludes_incomplete_shift_from_comparison(api):
    headers = session(api, "missing")
    report = api.post("/api/query", headers=headers, json={
        "question": "Покажи выпуск за последние 5 смен",
    }).json()
    assert report["status"] == "partial"
    assert "-4 %" in report["text"]
    assert any("2026-12-11 День" in note and "7 из 8" in note for note in report["notes"])


def test_invalid_or_empty_requests_have_distinct_status(api):
    headers = session(api)
    assert api.post("/api/query", headers=headers, json={"question": "   "}).status_code == 422
    assert api.post("/api/query", json={"question": "План"}).status_code == 422
    assert api.post("/api/query", headers=headers, json={"question": "Привет"}).json()["status"] == "clarification"
    assert investigate(api, headers, machine_code="S-999")["status"] == "no_data"
    sql = api.post("/api/calculations", headers=headers, json={
        "name": "query_production_metrics", "arguments": {"question": "Покажи выпуск"},
    })
    assert sql.status_code == 409


def test_result_store_rechecks_user_session_and_scope(tmp_path):
    store = SqliteResultStore(tmp_path / "tables.sqlite", "overlap")
    owner = ToolContext(run_id="turn-1", principal_id="alice", session_id="session-1", scope_ids=("S-102",))
    store.save_result(StoredResultTable(result_id="data"), context=owner)
    assert store.get_result("data", context=owner.model_copy(update={"run_id": "turn-2"})) is not None
    for changes in ({"principal_id": "bob"}, {"scope_ids": ()}, {"session_id": "session-2"}):
        assert store.get_result("data", context=owner.model_copy(update=changes)) is None
    assert store.get_result("data") is None


def test_separate_frontend_can_use_the_session_api(monkeypatch):
    frontend = "https://shopfloor.example.test"
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    monkeypatch.setenv("CORS_ORIGINS", f"http://localhost:5173, {frontend}:443/")
    with TestClient(create_app()) as api:
        preflight = api.options("/api/investigations", headers={
            "Origin": frontend,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-session-token",
        })
        assert preflight.status_code == 200
        assert preflight.headers["Access-Control-Allow-Origin"] == frontend
        assert "x-session-token" in preflight.headers["Access-Control-Allow-Headers"].lower()
        assert "Access-Control-Allow-Credentials" not in preflight.headers

        blocked = api.options("/api/investigations", headers={
            "Origin": "https://unlisted.example.test", "Access-Control-Request-Method": "POST",
        })
        assert blocked.status_code == 400
        assert "Access-Control-Allow-Origin" not in blocked.headers

        created = api.post("/api/sessions", json={}, headers={"Origin": frontend})
        assert created.status_code == 201
        assert created.headers["Cache-Control"] == "no-store"
        headers = {"Origin": frontend, "X-Session-Token": created.json()["session_token"]}
        response = api.post("/api/investigations", json={}, headers=headers)
        assert response.status_code == 200
        assert response.headers["Access-Control-Allow-Origin"] == frontend
        rid = response.json()["table_ids"][0]
        table_response = api.get(f"/api/tables/{rid}", headers=headers)
        assert table_response.status_code == 200
        assert table_response.headers["Cache-Control"] == "no-store"
        error_response = api.get(f"/api/tables/{rid}", headers={"Origin": frontend, **session(api)})
        assert error_response.status_code == 404
        assert error_response.headers["Cache-Control"] == "no-store"
        assert error_response.headers["Access-Control-Allow-Origin"] == frontend


@pytest.mark.parametrize("origin", ["*", "https://*.example.test", "https://example.test/api", "example.test"])
def test_invalid_cors_configuration_is_rejected(monkeypatch, origin):
    monkeypatch.setenv("CORS_ORIGINS", origin)
    with pytest.raises(ValueError, match="CORS_ORIGINS"):
        create_app()


def test_openapi_exposes_typed_responses_for_frontend(api):
    spec = api.get("/openapi.json").json()
    response_schemas = {
        ("/health", "get", "200"): "HealthResponse",
        ("/api/datasets", "get", "200"): "DatasetResponse",
        ("/api/sessions", "post", "201"): "SessionResponse",
        ("/api/investigations", "post", "200"): "QueryResponse",
        ("/api/tables/{result_id}", "get", "200"): "StoredResultTable",
        ("/api/sources/{source_id}", "get", "200"): "SourceResponse",
    }
    for (path, method, status), name in response_schemas.items():
        schema = spec["paths"][path][method]["responses"][status]["content"]["application/json"]["schema"]
        assert schema.get("items", schema)["$ref"] == f"#/components/schemas/{name}"
    headers = spec["paths"]["/api/query"]["post"]["parameters"]
    assert any(p["in"] == "header" and p["name"] == "X-Session-Token" and p["required"] for p in headers)
