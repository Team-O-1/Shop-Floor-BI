"""Golden replay through the scheduler and the same API as the production frontend."""
from contextlib import closing
from datetime import datetime, timedelta
from io import BytesIO
import json
import sqlite3
from time import monotonic, sleep
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from backend.main import create_app
from backend.llm.contracts import ProviderReply, ToolCall
from backend.llm.settings import LLMSettings


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "demo")


def connect(api, case="overlap", key="a"):
    reply = api.post("/api/sessions", json={"dataset": case, "workspace": key * 64})
    return {"X-Session-Token": reply.json()["session_token"]}


def inbox(api, headers):
    res = api.get("/api/watch", headers=headers)
    assert res.status_code == 200 and res.json()["errors"] == 0
    return res.json()


def scan(api, when, case="overlap"):
    api.app.state.watch.scan(datetime.fromisoformat(when), only=case)
    assert api.app.state.watch.health[case]["errors"] == 0


def ask(api, h, question):
    reply = api.post("/api/query", json={"question": question}, headers=h)
    assert reply.status_code == 200
    return reply.json()


def test_background_without_session():
    with TestClient(create_app(watch_interval=0.1)) as api:
        worker = api.app.state.watch
        end = monotonic() + 90
        while not worker.health["overlap"]["checked"] and monotonic() < end:
            sleep(.05)
        assert not api.app.state.runtime.sessions
        h = connect(api)
        feed = inbox(api, h)
        assert len(feed["shifts"]) == 50 and len(feed["decisions"][0]["reports"]) == 2
        assert len(api.app.state.watch.archives["overlap"].summaries("", "shift", limit=500)) == 198
        report = ask(api, h, "Покажи последний автоотчёт")
        assert "Недовыпуск 28%" in report["text"]
        assert any("11:20–12:00" in note for note in report["notes"])
        assert "demo_signals" in {r["tool"] for r in report["trace"]}
    assert not worker.thread.is_alive()


def test_model_reviews_closed_anomaly_and_saves_trace_without_browser():
    class Model:
        calls = 0
        investigated = []

        def complete(self, request):
            self.calls += 1
            if self.calls % 3 == 1:
                context = json.loads(request.prompt)["dialogue_context"]
                self.investigated.append(context)
                return ProviderReply(text='{"mode":"diagnose"}')
            if self.calls % 3 == 2:
                assert {"investigate_shift", "analyze_production"} <= {tool.name for tool in request.tools}
                call = ToolCall(name="investigate_shift", arguments={})
                return ProviderReply(provider="gigachat", assistant={"role": "assistant"}, calls=(call,))
            ids = [row["fact_id"] for row in json.loads(request.prompt)["facts"]]
            return ProviderReply(text=json.dumps({"sections": [{"kind": "summary", "fact_ids": ids}]}))

        def close(self):
            pass

    settings = LLMSettings.from_env({
        "LLM_PROVIDER": "gigachat", "GIGACHAT_CREDENTIALS": "test", "GIGACHAT_MODEL": "test",
        "LLM_AGENT_FIRST": "true",
    })
    model = Model()
    with TestClient(create_app(settings=settings, provider=model, watch_interval=0)) as api:
        watch = api.app.state.watch
        watch.scan(datetime(2026, 12, 11, 15, 59, 59), only="overlap", review=False)
        with watch.chat_request():
            scan(api, "2026-12-11T16:00")
            latest = watch.archives["overlap"].summaries("", "shift")[0]
            assert latest["good"] == 720 and not latest.get("model_review")
        assert model.calls == 0
        scan(api, "2026-12-11T16:00")
        scan(api, "2026-12-11T16:30")
        target = [c for c in model.investigated if "2026-12-11" in c and "Недовыпуск 28%" in c]
        assert len(target) == 1 and not api.app.state.runtime.sessions
        h = connect(api)
        feed = inbox(api, h)
        assert feed["shifts"][0]["model_review"] == "model"
        report = ask(api, h, "Покажи последний автоотчёт")
        assert report["engine"] == "gigachat" and report["answer_source"] == "model"
        assert "**Результат**" in report["text"]
        evidence = next(t for t in (api.get("/api/tables/" + ref, headers=h).json()
                                    for ref in report["table_ids"]) if t["source_tool"] == "reconcile_losses")
        assert evidence["metadata"]["summary"]["residual_qty"] == 136.58
        assert len([r for r in report["trace"] if r["tool"] == "investigate_shift"]) == 2
        assert len(feed["decisions"][0]["reports"]) == 2


def test_background_yields_when_a_new_chat_arrives_between_model_steps():
    class Model:
        calls = 0
        watch = None

        def complete(self, request):
            self.calls += 1
            with self.watch.chat_request():
                return ProviderReply(text='{"mode":"diagnose"}')

        def close(self):
            pass

    settings = LLMSettings.from_env({
        "LLM_PROVIDER": "gigachat", "GIGACHAT_CREDENTIALS": "test", "GIGACHAT_MODEL": "test",
        "LLM_AGENT_FIRST": "true",
    })
    model = Model()
    with TestClient(create_app(settings=settings, provider=model, watch_interval=0)) as api:
        model.watch = api.app.state.watch
        scan(api, "2026-12-11T16:00")
        assert model.calls == 1
        latest = model.watch.archives["overlap"].summaries("", "shift")[0]
        assert latest["good"] == 720 and not latest.get("model_review")


def test_close_once_templates_session_restart_and_files(tmp_path):
    with TestClient(create_app(state_dir=tmp_path, watch_interval=0)) as api:
        h = connect(api)
        scan(api, "2026-12-11T15:59:59")
        feed = inbox(api, h)
        assert len(feed["shifts"]) == 50 and feed["shifts"][0]["shift"] == "night"
        saved = ask(api, h, "Создай шаблон «Для ОТК» по доле брака в Excel")
        assert saved["publication"]["charts"][0]["keys"] == ["defect_rate_pct"]
        assert saved["publication"]["formats"] == ["xlsx"]
        assert ask(api, h, "Создай шаблон «Для ОТК» по браку")["status"] == "clarification"
        scan(api, "2026-12-11T13:00:00+00:00")
        feed = inbox(api, h)
        latest = feed["shifts"][0]
        assert latest["alerts"] == ["Недовыпуск 28%", "Простой 65 мин"]
        assert latest["good"] == 720 and latest["plan"] == 1000
        night = next(r for r in feed["shifts"] if r["machine"] == "S-102" and r["shift"] == "night")
        assert latest["state"] == "alert" and night["state"] == "ok"
        rule = feed["templates"][0]
        assert len(rule["reports"]) == 2
        rid = rule["reports"][0]["id"]
        path = f"/api/watch/files/{rid}.xlsx"
        file = api.get(path, headers=h)
        assert file.headers["cache-control"] == "no-store"
        with ZipFile(BytesIO(file.content)) as book:
            assert book.testzip() is None and "xl/charts/chart1.xml" in book.namelist()
            assert "Для ОТК" in book.read("xl/sharedStrings.xml").decode()
        assert api.get(path.replace(".xlsx", ".docx"), headers=h).status_code == 404
        word = api.get("/api/watch/files/" + latest["id"] + ".docx", headers=h)
        with ZipFile(BytesIO(word.content)) as doc:
            assert "11:20–12:00" in doc.read("word/document.xml").decode()
        scan(api, "2026-12-11T16:01:00")
        assert inbox(api, h)["templates"][0]["reports"] == rule["reports"]
        assert api.get(path, headers=h).content == file.content
        other = connect(api, key="b")
        assert not inbox(api, other)["templates"]
        assert api.get(path, headers=other).status_code == 404
        assert api.post(f"/api/watch/reports/{rid}/open", headers=other).status_code == 404
        assert api.get(path, headers=connect(api, "late")).status_code == 404
        review = feed["decisions"][0]["reports"][0]["id"]
        api.app.state.runtime.find_session(h["X-Session-Token"]).scope_ids = ("S-102",)
        assert not inbox(api, h)["decisions"]
        assert api.get(f"/api/watch/files/{review}.xlsx", headers=h).status_code == 404
        assert api.get(path, headers=h).status_code == 404
    with TestClient(create_app(state_dir=tmp_path, watch_interval=0)) as api:
        h = connect(api)
        scan(api, "2026-12-11T17:00:00")
        assert api.get(path, headers=h).content == file.content
        result = ask(api, h, "Примени шаблон «Для ОТК» за 2026-12-10, дневная смена")
        assert result["status"] == "ok" and "2026-12-10 День" in result["text"]
        assert ask(api, h, "Примени шаблон «Для ОТК» за 2026-12-10")["status"] == "clarification"
        rid = result["table_ids"][0]
        assert api.get("/api/tables/" + rid, headers=connect(api)).status_code == 404


def test_thresholds_pause_and_recover_missing_hour():
    with TestClient(create_app(watch_interval=0)) as api:
        h = connect(api, "missing")
        scan(api, "2026-12-11T15:00:00", "missing")
        config = dict(name="Мастер", shift="day", metric="output", gap_pct=35, stop_min=70, formats=["docx"])
        rule = api.post("/api/watch/templates", json=config, headers=h).json()
        switch = "/api/watch/templates/" + rule["id"] + "/switch"
        assert api.post(switch, headers=h, json={"enabled": False}).status_code == 200
        scan(api, "2026-12-11T16:00:00", "missing")
        feed = inbox(api, h)
        assert feed["shifts"][0]["state"] == "partial" and feed["shifts"][0]["gap"] is None
        assert len(feed["templates"][0]["reports"]) == 1
        assert api.post(switch, headers=h, json={"enabled": True}).status_code == 200
        scan(api, "2026-12-11T16:01:00", "missing")
        reports = inbox(api, h)["templates"][0]["reports"]
        assert len(reports) == 2 and reports[0]["state"] == "partial"
        db = api.app.state.runtime.datasets["missing"].database
        with closing(sqlite3.connect(db.path)) as conn, conn:
            conn.execute("""
                INSERT INTO production_metrics(recorded_at,shift_id,workshop_id,line_id,machine_id,
                                               planned_qty,actual_qty,defect_qty,order_status)
                SELECT starts_at,shift_id,1,1,1,125,0,0,'completed' FROM demo_hourly_plan
                WHERE machine_id=1 AND starts_at='2026-12-11T11:00:00'
            """)
        scan(api, "2026-12-11T16:02:00", "missing")
        feed = inbox(api, h)
        changed = feed["templates"][0]["reports"]
        assert changed[0]["id"] == reports[0]["id"] and changed[0]["received"] == 8
        assert changed[0]["gap"] == 28 and "Недовыпуск 28%" not in changed[0]["alerts"]
        assert "Недовыпуск 28%" in feed["shifts"][0]["alerts"]


@pytest.mark.parametrize(("case", "state"), [("overlap", "lost"), ("late", "review"), ("missing", "partial")])
def test_checkpoints_never_use_the_future(case, state):
    with TestClient(create_app(watch_interval=0)) as api:
        h = connect(api, case)
        scan(api, "2026-11-30T15:59:59", case)
        assert inbox(api, h)["decisions"][0]["reports"] == []
        scan(api, "2026-11-30T16:00:00", case)
        first, = inbox(api, h)["decisions"][0]["reports"]
        assert first["horizon"] == 3
        scan(api, "2026-12-07T15:59:59", case)
        assert inbox(api, h)["decisions"][0]["reports"] == [first]
        scan(api, "2026-12-07T16:00:00", case)
        last, original = inbox(api, h)["decisions"][0]["reports"]
        assert first == original and last["state"] == state and last["horizon"] == 10
        if case == "overlap":
            assert first["effects"] == [8, 10, 12] and last["effects"][-3:] == [0, 0, 0]
            assert "Улучшение исчезло" in ask(api, h, "Проверь эффект ремонта R-17 через 10 смен")["text"]
        elif case == "missing":
            assert last["effects"][2] is None
        else:
            assert last["effects"] == [0] * 10


def test_decision_link_to_shift_and_comparable_followups():
    with TestClient(create_app(watch_interval=0)) as api:
        h = connect(api)
        scan(api, "2026-12-11T16:00:00")
        shift = inbox(api, h)["shifts"][0]
        result = api.post("/api/watch/decisions", headers=h, json={"name": "Проверка привода", "after": shift["id"]})
        assert result.status_code == 201
        assert inbox(api, h)["decisions"][0]["count"] == 0
        db = api.app.state.runtime.datasets["overlap"].database
        with closing(sqlite3.connect(db.path)) as conn, conn:
            assert conn.execute("SELECT COUNT(*) FROM incident_actions").fetchone()[0] == 4
            for day in range(12, 23):
                start = datetime(2026, 12, day, 8)
                shift_id = conn.execute(
                    "INSERT INTO shifts(shift_name,shift_type,start_time,end_time) VALUES(?,'day',?,?)",
                    (f"{start.date()} День", start.isoformat(), (start + timedelta(hours=8)).isoformat())).lastrowid
                for i in range(8):
                    at = start + timedelta(hours=i)
                    conn.execute("INSERT INTO demo_hourly_plan VALUES(1,?,?,?,125,?,'серия')",
                                 (shift_id, at.isoformat(), (at + timedelta(hours=1)).isoformat(),
                                  "P-2" if day == 12 and i == 7 else "P-1"))
                    conn.execute("""
                        INSERT INTO production_metrics(recorded_at,shift_id,workshop_id,line_id,machine_id,
                                                       planned_qty,actual_qty,defect_qty,order_status)
                        VALUES (?,?,1,1,1,125,?,0,'completed')
                    """, (at.isoformat(), shift_id, 120 if day < 20 else 110))
        scan(api, "2026-12-15T16:00:00")
        decision = inbox(api, h)["decisions"][0]
        assert decision["count"] == 3 and decision["reports"][0]["effects"] == [10, 10, 10]
        scan(api, "2026-12-22T16:00:00")
        latest = inbox(api, h)["decisions"][0]
        assert latest["count"] == 10 and latest["reports"][0]["state"] == "lost"
        assert {r["source"] for r in inbox(api, connect(api, key="c"))["decisions"]} == {"incident_actions"}
        rid = latest["reports"][0]["id"]
        read = api.post("/api/watch/reports/" + rid + "/open", headers=h).json()
        assert len(read["publication"]["charts"][0]["points"]) == 10


def test_unavailable_sources_keep_balance_and_retry(monkeypatch):
    from backend.tools.base import ToolDependencyError

    with TestClient(create_app(watch_interval=0)) as api:
        h = connect(api)
        db = api.app.state.runtime.datasets["overlap"].database
        original = db.execute_query

        def degraded(*args, **kwargs):
            if {"demo_signals", "incident_actions", "downtime_events"}.intersection(kwargs.get("allowed_tables", ())):
                raise ToolDependencyError("Ошибка выгрузки")
            return original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(db, "execute_query", degraded)
            api.app.state.watch.scan(only="overlap")
            feed = api.get("/api/watch", headers=h).json()
            assert feed["errors"] and not feed["decisions"]
            shift = feed["shifts"][0]
            assert shift["state"] == "partial" and shift["good"] == 720 and shift["stopped"] is None
            assert ask(api, h, "Покажи последний автоотчёт")["status"] == "partial"
        scan(api, "2026-12-11T16:05:00")
        recovered = inbox(api, h)["shifts"][0]
        assert recovered["id"] == shift["id"] and recovered["stopped"] == 65
        assert "12:20–12:40 · Снижение скорости" in recovered["intervals"]
        assert "14:05–14:15 · Сбой канала датчика" in recovered["intervals"]


def test_automatic_order_mix_per_closed_pair_and_scope():
    with TestClient(create_app(watch_interval=0)) as api:
        h = connect(api)
        scan(api, "2026-11-28T15:59:59")
        assert len(inbox(api, h)["pairs"]) == 3
        scan(api, "2026-11-28T16:00:00")
        latest = inbox(api, h)["pairs"][0]
        assert latest["state"] == "reversed" and latest["day"] == "2026-11-28"
        assert "-17 шт/ч" in latest["summary"] and "+8 шт/ч" in latest["summary"]
        path = "/api/watch/reports/" + latest["id"] + "/open"
        opened = api.post(path, headers=h).json()
        assert [p["values"] for p in opened["publication"]["charts"][0]["points"]] == [[72.5, 85], [89.5, 77]]
        api.app.state.runtime.find_session(h["X-Session-Token"]).scope_ids = ("S-102",)
        assert not inbox(api, h)["pairs"] and api.post(path, headers=h).status_code == 404
        scan(api, "2026-11-30T16:00:00", "missing")
        pair = inbox(api, connect(api, "missing"))["pairs"][0]
        assert pair["state"] == "partial" and "Нет полной пары" in pair["summary"]
