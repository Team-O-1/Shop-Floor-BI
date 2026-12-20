"""Golden chat requests and scheduled briefings against isolated synthetic data."""
from contextlib import closing
from datetime import datetime
from io import BytesIO
import sqlite3
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from backend.main import create_app


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    with TestClient(create_app(watch_interval=0)) as client:
        yield client


def connect(api, case="overlap", owner="a"):
    session = api.post("/api/sessions", json={"dataset": case, "workspace": owner * 64}).json()
    return {"X-Session-Token": session["session_token"]}


def ask(api, h, question, status="ok"):
    result = api.post("/api/query", headers=h, json={"question": question})
    assert result.status_code == 200
    reply = result.json()
    assert reply["status"] == status, reply["text"]
    return reply


def tables(api, h, reply):
    return [api.get("/api/tables/" + ref, headers=h).json() for ref in reply["table_ids"]]


def test_daily_briefing_after_each_close_and_files(api):
    h = connect(api)
    watch = api.app.state.watch
    watch.scan(datetime(2026, 12, 11, 15, 59), only="overlap")
    before = api.get("/api/watch", headers=h).json()["briefings"][0]
    assert "960 из 1000" in before["summary"]
    assert "960 из 1000" in ask(api, h, "Что включить в повестку совещания?")["text"]
    watch.scan(datetime(2026, 12, 11, 16), only="overlap")
    feed = api.get("/api/watch", headers=h).json()
    assert len(feed["briefings"]) == 15 and feed["briefings"][0]["id"] == before["id"]
    assert feed["briefings"][0]["midnight_snapshot"] is None
    watch.scan(datetime(2026, 12, 12, 0), only="overlap")
    midnight = api.get("/api/watch", headers=h).json()["briefings"][0]
    assert midnight["id"] == before["id"] and midnight["day"] == "2026-12-11"
    assert midnight["midnight_snapshot"] == "2026-12-12T00:00:00"
    assert "1680 из 2000" in midnight["summary"]
    result = ask(api, h, "Подготовь сводку за 2026-12-11 для планёрки в Excel и Word")
    assert "1680 из 2000" in result["text"] and "48000 ₽" in result["text"]
    assert "11:00–12:00" in result["text"]
    assert [r["values"][0] for r in result["publication"]["charts"][0]["points"]] == [24087, 20313, 3600]
    ranking, ledger = tables(api, h, result)
    assert len(ledger["rows"]) == 16 and ledger["rows"][11]["production_id"]
    assert sum(r["loss_qty"] for r in ranking["rows"]) == 320
    for ext, filename in [("docx", "word/document.xml"), ("xlsx", "xl/sharedStrings.xml")]:
        data = api.get(f"/api/watch/files/{before['id']}.{ext}", headers=h)
        with ZipFile(BytesIO(data.content)) as file:
            assert "48000" in file.read(filename).decode()
    other = connect(api, owner="b")
    assert api.get("/api/tables/" + ledger["result_id"], headers=other).status_code == 404
    api.app.state.runtime.find_session(other["X-Session-Token"]).scope_ids = ("S-103",)
    assert api.get(f"/api/watch/files/{before['id']}.xlsx", headers=other).status_code == 404
    assert "S-103" in ask(api, other, "Покажи планёрку")["text"]


def test_daily_briefing_revises_same_snapshot_when_shift_facts_arrive_late(api):
    h = connect(api)
    watch = api.app.state.watch
    db = api.app.state.runtime.datasets["overlap"].database
    late_hours = "recorded_at>='2026-12-11T08:00:00'"
    with closing(sqlite3.connect(db.path)) as conn, conn:
        saved = conn.execute(f"SELECT * FROM production_metrics WHERE {late_hours}").fetchall()
        conn.execute(f"DELETE FROM production_metrics WHERE {late_hours}")
    watch.scan(datetime(2026, 12, 12, 0), only="overlap")
    feed = api.get("/api/watch", headers=h).json()
    before = feed["briefings"][0]
    assert before["midnight_snapshot"] == "2026-12-12T00:00:00"
    assert "960 из 1000" in before["summary"] and before["state"] == "partial"
    assert all(s["day"] != "2026-12-11" or s["shift"] != "day" for s in feed["shifts"])
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.executemany("INSERT INTO production_metrics VALUES (" + ",".join("?" for _ in saved[0]) + ")", saved)
    watch.scan(datetime(2026, 12, 12, 0, 15), only="overlap")
    revisions = api.get("/api/watch", headers=h).json()["briefings"]
    assert revisions[0]["id"] == before["id"] and "1680 из 2000" in revisions[0]["summary"]


def test_forecast_does_not_consume_future_values(api):
    h = connect(api)
    q = "На 14:00 какой прогноз выпуска S-102 до конца дневной смены?"
    result = ask(api, h, q)
    summary, source = tables(api, h, result)
    assert source["source_tool"] == "forecast_inputs"
    assert [r["projected_qty"] for r in summary["rows"]] == [710, 780]
    assert "260 шт/ч" in result["text"] and "220 шт." in result["text"]
    assert all(r["actual_qty"] is None and r["production_id"] is None for r in source["rows"][6:])
    db = api.app.state.runtime.datasets["overlap"].database
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute("UPDATE production_metrics SET actual_qty=0 WHERE recorded_at>='2026-12-11T14:00:00'")
    assert ask(api, h, q)["text"] == result["text"]
    assert "740 шт." in ask(api, h, "А если темп 130 шт/ч?")["text"]
    assert "предел" in ask(api, h, "А если темп 200 шт/ч?", "no_data")["text"]
    assert "960 из 1000" in ask(api, h, "Прогноз на 12:00 за 2026-12-10")["text"]


def test_forecast_context_and_night(api):
    h = connect(api)
    early = ask(api, h, "Выполним план к концу ночной смены S-102 на 04:00?")
    assert "960" in early["text"] and "130 шт/ч" in early["text"]
    scenario = ask(api, h, "А если темп 130 шт/ч?")
    assert "04:00" in scenario["text"] and "итог 1000 шт." in scenario["text"]
    ask(api, h, "Прогноз на 04:15", "clarification")
    ask(api, h, "Прогноз на 08:00", "no_data")
    assert "816 из 880" in ask(api, h, "Прогноз S-103 до конца смены")["text"]


def test_missing_hour_is_not_zero(api):
    h = connect(api, "missing")
    brief = ask(api, h, "Утренняя сводка", "partial")
    assert "15/16" in brief["text"] and "11:00" in brief["notes"][0]
    result = ask(api, h, "Сколько выпустим до конца смены?", "partial")
    assert "от 480 до 930" in result["text"] and "11:00" in result["notes"][0]
    assert "740–890" in ask(api, h, "А если темп 130 шт/ч?", "partial")["text"]
    matches = ask(api, h, "Что помогало в похожих случаях?", "partial")
    assert "M-01" in matches["text"] and "пропущенные" in matches["notes"][0]


@pytest.mark.parametrize(("case", "refs", "effects"), [
    ("overlap", ["M-01", "M-02", "M-05"], [[12, 12], [8, 0], [6, None]]),
    ("late", ["M-03", "M-04"], [[10, 10], [0, 0]]),
])
def test_similar_cases_require_matching_evidence(api, case, refs, effects):
    h = connect(api, case)
    result = ask(api, h, "Найди похожие проблемы и покажи, какие меры помогли")
    charts = result["publication"]["charts"]
    assert [point["values"] for point in charts[0]["points"]] == effects
    summary, ledger, journal, history = tables(api, h, result)
    assert [row["case_id"] for row in summary["rows"]] == refs
    assert "сохранилось" in summary["rows"][0]["outcome"]
    assert history["source_tool"] == "action_history" and len(ledger["rows"]) == 8
    assert journal["rows"][0]["event_id"] == 1
    assert all(r["shift_date"] < "2026-12-11" for r in history["rows"])
    saved = ask(api, h, "Теперь в Excel")
    assert saved["table_ids"] == result["table_ids"]
    assert api.get("/api/reports/" + saved["publication"]["id"] + ".xlsx", headers=h).status_code == 200
    absent = ask(api, h, "Похожие случаи за 2026-12-10", "partial")
    assert not absent["publication"]["charts"] and "M-01" not in absent["text"]
    assert "S-103" in ask(api, h, "Похожие случаи на S-103", "partial")["text"]


def test_personal_cases_are_private_and_use_only_prior_observations(api):
    h = connect(api)
    watch = api.app.state.watch
    watch.scan(datetime(2026, 12, 11, 16), only="overlap")
    shift = api.get("/api/watch", headers=h).json()["shifts"][0]
    decision = dict(name="Контроль натяжения мастером", after=shift["id"])
    assert api.post("/api/watch/decisions", json=decision, headers=h).status_code == 201
    db = api.app.state.runtime.datasets["overlap"].database
    with closing(sqlite3.connect(db.path)) as conn, conn:
        for day in range(12, 16):
            date = f"2026-12-{day}"
            sid = conn.execute(
                "INSERT INTO shifts(shift_name,shift_type,start_time,end_time) VALUES(?,'day',?,?)",
                (date + " День", date + "T08:00:00", date + "T16:00:00")).lastrowid
            for hour in range(8, 16):
                stamp = f"{date}T{hour:02}:00:00"
                conn.execute("INSERT INTO demo_hourly_plan VALUES(1,?,?,?,125,'P-1','серия')",
                             (sid, stamp, f"{date}T{hour+1:02}:00:00"))
                conn.execute("""
                    INSERT INTO production_metrics(recorded_at,shift_id,workshop_id,line_id,machine_id,
                                                   planned_qty,actual_qty,defect_qty,order_status)
                    VALUES (?,?,1,1,1,125,?,0,'completed')
                """, (stamp, sid, 0 if day == 15 and hour == 10 else 120))
        conn.execute("INSERT INTO downtime_events VALUES (2,1,1,?,?,?,?, 'Остановка подачи','Тест')",
                     (sid, date + "T10:00:00", date + "T11:00:00", 60))
    watch.scan(datetime(2026, 12, 15, 16), only="overlap")
    q = "Что помогало в похожих случаях за 2026-12-15?"
    response = ask(api, h, q)
    assert decision["name"] in response["text"]
    assert decision["name"] not in ask(api, connect(api, owner="c"), q)["text"]
    assert decision["name"] not in ask(api, h, "Похожие случаи за 2026-12-11")["text"]
    morning = ask(api, h, "Сводка для планёрки за 2026-12-11 на 08:00")
    assert "960 из 1000" in morning["text"] and "720" not in morning["text"]
    ask(api, h, "Что помогло при сбое датчика?", "no_data")


def test_orders_distinguish_missed_deadlines_from_closing_backlog(api):
    h = connect(api)
    result = ask(api, h, "Какие заказы под риском на 14:00?")
    risk, choices, curve, allocation, orders, facts, resources = tables(api, h, result)
    assert [t["source_tool"] for t in (allocation, orders, facts, resources)] == [
        "order_allocation", "demo_commitments", "forecast_inputs", "demo_support"]
    assert set(result["source_ids"]) == set(result["table_ids"])
    assert [r["order_code"] for r in orders["rows"]] == ["Z-401", "Z-402", "Z-403"]
    assert [r["actual_qty"] for r in facts["rows"]] == [125, 125, 0, 0, 112, 118, None, None]
    assert [r["main_qty"] for r in risk["rows"]] == [595, 652, 710]
    assert [r["late_qty"] for r in risk["rows"]] == [0, 58, 290]
    assert [r["unfinished"] for r in risk["rows"]] == [0, 0, 290]
    assert sum(r["penalty"] for r in risk["rows"]) == 34800
    assert [c["unit"] for c in result["publication"]["charts"]] == ["шт.", "₽", "₽"]
    assert [p["values"] for p in result["publication"]["charts"][0]["points"]] == [[550, 0], [102, 58], [0, 290]]
    assert len(choices["rows"]) == 4 and len(allocation["rows"]) == 12
    for option in choices["rows"]:
        rows = [r for r in allocation["rows"] if r["scenario"] == option["scenario"]]
        for r in rows:
            assert r["on_time"] + r["late_qty"] == r["ordered_qty"]
            assert r["on_time"] <= max(0, r["main_qty"] + r["extra_qty"] - r["prior_qty"])
        assert option["late_qty"] == sum(r["late_qty"] for r in rows)
        assert option["total_cost"] == sum(r["penalty"] for r in rows) + option["activation_cost"]
        assert option["unfinished"] == sum(r["unfinished"] for r in rows)
    db = api.app.state.runtime.datasets["overlap"].database
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute("UPDATE production_metrics SET actual_qty=0 WHERE recorded_at>='2026-12-11T14:00:00'")
    assert ask(api, h, "Какие заказы опоздают?")["text"] == result["text"]


def test_order_costs_context_and_selected_chart_in_exports(api):
    h = connect(api)
    compare = ask(api, h, "Сравни склад и резерв в Excel и Word")
    charts = compare["publication"]["charts"]
    assert charts[0]["keys"] == ["total_cost"]
    assert [p["values"][0] for p in charts[0]["points"]] == [15400, 16200, 20000, 34800]
    choices = tables(api, h, compare)[0]
    best = choices["rows"][0]
    assert (best["stock_qty"], best["stock_at"]) == (120, "14:25")
    assert (best["reserve_qty"], best["reserve_at"], best["reserve_end"]) == (170, "14:15", "15:40")
    assert choices["metadata"]["order_controls"]["savings"] == 19400
    report = "/api/reports/" + compare["publication"]["id"]
    for ext, filename in [("docx", "word/document.xml"), ("xlsx", "xl/sharedStrings.xml")]:
        data = api.get(f"{report}.{ext}?chart=2", headers=h)
        with ZipFile(BytesIO(data.content)) as file:
            body = file.read(filename).decode()
            assert "Дополнительные затраты" in body and "14:21" in body and "19400" in body
            if ext == "xlsx":
                assert "Задание резерву" in body and "Z-403" in body and "xl/charts/chart1.xml" in file.namelist()
    assert api.get(report + ".xlsx", headers=connect(api, owner="b")).status_code == 404
    assert "Резерв, 16200 ₽" in ask(api, h, "Теперь без склада")["text"]
    assert "34800 ₽" in ask(api, h, "Теперь без склада и резерва")["text"]
    reset = ask(api, h, "Сбрось условия по заказам")
    assert "19400 ₽" in reset["text"]
    request = ("Сравни варианты по заказам S-102 за 2026-12-11 днём на 14:00, "
               "со складом, с резервом, ожидание 30 минут, темп 130 шт/ч")
    reply = ask(api, h, request)
    assert reply["publication"]["charts"][0]["keys"] == ["total_cost"]
    assert "Решение в 14:30" in reply["text"] and "130 шт/ч" in reply["text"]


def test_wait_price_and_first_missed_minute(api):
    h = connect(api)
    result = ask(api, h, "До какого времени можно принять решение?")
    curve = tables(api, h, result)[0]
    assert curve["metadata"]["order_controls"]["latest"] == "14:20"
    by_time = {r["decide_at"]: r for r in curve["rows"]}
    assert by_time["14:20"]["min_late"] == 0
    assert by_time["14:21"]["min_late"] == 2 and by_time["14:21"]["wait_cost"] == 160
    assert by_time["14:30"]["total_cost"] == 17000 and by_time["14:30"]["wait_cost"] == 1600
    assert by_time["16:00"]["scenario"] == "Текущий план"
    for q in ["А если подождать 30 минут?", "Сколько стоит подождать 30 минут?", "А если решим в 14:30?"]:
        delayed = ask(api, h, q)
        assert "1600 ₽" in delayed["text"] and "Опоздают 20 шт." in delayed["text"]
    assert "20200 ₽" in ask(api, h, "Теперь без склада")["text"]
    assert "17800 ₽" in ask(api, h, "А если темп 130 шт/ч?")["text"]
    reset = ask(api, h, "Без ожидания, с резервом, темп по факту")
    assert "Решение в 14:00" in reset["text"] and "Резерв, 16200 ₽" in reset["text"]
    ask(api, h, "Подождём -5 минут", "clarification")
    ask(api, h, "Подождём 121 минуту", "no_data")
    ask(api, h, "А если темп 151 шт/ч?", "no_data")


def test_cost_minimum_may_leave_a_late_order(api):
    h = connect(api)
    ask(api, h, "Прогноз до конца смены на 14:00 за 2026-12-10")
    result = ask(api, h, "Как дешевле спасти заказы?")
    assert "Текущий план, 3200 ₽" in result["text"]
    assert "15:35 включительно (Склад, 6400 ₽)" in result["text"]
    choice, risk, curve = tables(api, h, result)[:3]
    assert choice["rows"][0]["late_qty"] == 40
    assert risk["rows"][2]["order_code"] == "Z-303"
    assert curve["rows"][0]["min_late"] == 0 and curve["rows"][0]["late_qty"] == 40
    assert "все заказы готовы" in ask(api, h, "А если темп 150 шт/ч?")["text"]
    ask(api, h, "Риск заказов за 2026-12-12", "no_data")
    ask(api, h, "Какие заказы под риском вчера?", "clarification")
    ask(api, h, "Какие заказы под риском на 14:15?", "clarification")
    assert "S-103" in ask(api, h, "Сроки заказов S-103")["text"]


def test_incomplete_measurements_and_quality_hold(api):
    h = connect(api, "missing")
    result = ask(api, h, "Сравни склад и резерв", "partial")
    assert "от 70 до 520" in result["text"] and "11:00" in result["notes"][0]
    assert "Минимум затрат" not in result["text"]
    assert len(result["publication"]["charts"]) == 1
    risk, contracts, facts = tables(api, h, result)
    assert facts["rows"][3]["state"] == "Пропуск"
    assert sum(r["penalty_max"] for r in risk["rows"]) == 62200
    h = connect(api, "late")
    held = ask(api, h, "Сравни варианты по заказам")
    assert "ожидает отк" in held["text"] and "опоздают минимум 90" in held["text"]
    choices = tables(api, h, held)[0]
    assert [r["scenario"] for r in choices["rows"]] == ["Резерв", "Текущий план"]
    assert choices["metadata"]["order_controls"]["available"] == ["Резерв"]


def test_order_scope_and_support_failure(api):
    h = connect(api)
    other = connect(api, owner="b")
    session = api.app.state.runtime.find_session(h["X-Session-Token"])
    session.scope_ids = ("S-102",)
    result = ask(api, h, "Сравни склад и резерв", "partial")
    choices = tables(api, h, result)
    assert [r["scenario"] for r in choices[0]["rows"]] == ["Склад", "Текущий план"]
    assert "S-103" not in str(choices)
    assert api.get("/api/tables/" + choices[-1]["result_id"], headers=other).status_code == 404
    session.scope_ids = ("S-103",)
    assert not ask(api, h, "Риск заказов", "error")["table_ids"]
    db = api.app.state.runtime.datasets["overlap"].database
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute("ALTER TABLE demo_support RENAME TO offline")
    limited = ask(api, other, "Риск заказов", "partial")
    assert "348 шт." in limited["text"] and "недоступны" in limited["notes"][0]


def test_named_order_uses_whole_queue_and_carries_to_next_scenario(api):
    h = connect(api)
    result = ask(api, h, "Почему опоздает заказ Z-402?")
    assert "Ожидается 652 шт." in result["text"] and "предыдущим заказам требуется 550 шт." in result["text"]
    assert "102 из 160" in result["text"] and "58 × 200 = 11600 ₽" in result["text"]
    assert "Для Z-402 в срок готовы 160 из 160 шт." in result["text"]
    follow = ask(api, h, "А если только резерв?")
    assert "Для Z-402" in follow["text"] and "Резерв, 16200 ₽" in follow["text"]
    assert len(tables(api, h, follow)[0]["rows"]) == 2
    ask(api, h, "Чем рискуем по Z-999?", "no_data")
    ask(api, h, "А по Z-402 и Z-403?", "clarification")
    ask(api, h, "Сроки заказов за 2026-02-31", "clarification")
    assert "Штраф 34800 ₽" in ask(api, h, "Какие заказы под риском?")["text"]
    h = connect(api, "missing")
    assert "По Z-402 могут опоздать от 0 до 160" in ask(api, h, "Сроки Z-402", "partial")["text"]
