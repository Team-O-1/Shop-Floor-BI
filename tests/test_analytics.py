"""Contract checks for the same query, table and download routes used by the UI."""
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from backend.main import create_app

FIVE = "Построй график плана и выпуска за последние пять смен в Excel и Word"
MIX = "Сравни S-102 и S-103 с учётом сложности заказов"


@pytest.fixture(scope="module")
def api():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_PROVIDER", "demo")
        with TestClient(create_app()) as client:
            yield client


def session(api, case="overlap"):
    return {"X-Session-Token": api.post("/api/sessions", json={"dataset": case}).json()["session_token"]}


def ask(api, owner, text, status="ok"):
    reply = api.post("/api/query", headers=owner, json={"question": text})
    assert reply.status_code == 200
    data = reply.json()
    assert data["status"] == status, data["text"]
    assert data["data_origin"] == "synthetic_demo"
    return data


def table(api, owner, result, index=0):
    rid = result["table_ids"][index]
    return api.get("/api/tables/" + rid, headers=owner).json()


def office(api, owner, report, ext, chart=0):
    url = f"/api/reports/{report['publication']['id']}.{ext}?chart={chart}"
    reply = api.get(url, headers=owner)
    assert reply.status_code == 200
    assert reply.headers["Cache-Control"] == "no-store"
    assert reply.headers["Content-Disposition"].endswith(ext + '"')
    with ZipFile(BytesIO(reply.content)) as archive:
        assert archive.testzip() is None
        files = {path: archive.read(path).decode() for path in archive.namelist() if path.endswith(".xml")}
        for source in files.values():
            assert owner["X-Session-Token"] not in source
            ElementTree.fromstring(source)
        return files


def test_chart_filter_export_uses_exact_rows(api):
    h = session(api)
    result = ask(api, h, FIVE)
    pub = result["publication"]
    assert pub["expanded"] and pub["formats"] == ["xlsx", "docx"]
    view = pub["charts"][0]
    source = table(api, h, result)
    assert view["unit"] == "шт." and view["result_id"] == source["result_id"]
    assert [p["values"] for p in view["points"]] == [[1000, 960]] * 4 + [[1000, 720]]
    for point in view["points"]:
        row = source["rows"][point["row"]]
        assert point["label"].startswith(row["shift_name"])
        assert [row[key] for key in view["keys"]] == point["values"]
    filtered = ask(api, h, "А теперь только ночные")
    assert filtered["publication"]["expanded"]
    points = filtered["publication"]["charts"][0]["points"]
    assert len(points) == 5 and all("Ночь" in p["label"] and p["values"] == [1000, 960] for p in points)
    graph = ask(api, h, "Нарисуй график брака в штуках")
    saved = ask(api, h, "Теперь в Excel и Word")
    assert saved["table_ids"] == graph["table_ids"] == filtered["table_ids"]
    assert saved["publication"]["charts"][0]["keys"] == ["defect_qty"]
    assert all(p["values"] == [16] for p in saved["publication"]["charts"][0]["points"])
    # The original snapshot remains downloadable after changing both scope and metric.
    book = office(api, h, result, "xlsx")
    assert "xl/charts/chart1.xml" in book
    overview = book["xl/worksheets/sheet1.xml"]
    assert "'01 get_production_metrics'!" in overview and "<v>720</v>" in overview
    assert "<f>" not in book["xl/worksheets/sheet2.xml"]
    assert "Синтетические данные" in book["xl/sharedStrings.xml"]
    word = office(api, h, result, "docx", 3)
    assert "Отклонение от плана" in word["word/document.xml"]
    assert source["result_id"] in word["word/document.xml"] and "Синтетические" in word["word/footer1.xml"]


def test_report_permissions_and_bad_selections(api):
    h, other = session(api), session(api)
    assert ask(api, other, "Сделай отчёт Word", "clarification")["publication"] is None
    result = ask(api, h, MIX)
    path = "/api/reports/" + result["publication"]["id"] + ".xlsx"
    assert api.get(path).status_code == 422
    assert api.get(path, headers={"X-Session-Token": "x" * 32}).status_code == 401
    assert api.get(path, headers=other).status_code == 404
    assert api.get(path + "?chart=9", headers=h).status_code == 422
    assert api.get("/api/reports/" + result["table_ids"][0] + ".xlsx", headers=h).status_code == 404
    api.app.state.runtime.find_session(h["X-Session-Token"]).scope_ids = ("S-102",)
    assert api.get(path, headers=h).status_code == 404
    assert not ask(api, h, MIX, "error")["table_ids"]


@pytest.mark.parametrize("q", ["Проверь по минутам подачу, скорость и датчик", "Что показывает телеметрия S-102?"])
def test_from_hourly_losses_to_independent_signals(api, q):
    h = session(api)
    loss = ask(api, h, "Найди худшую смену S-102 за последние пять смен и разложи потери по часам")
    assert loss["publication"]["charts"][0]["points"][3]["values"] == [0, 41.67, 83.33]
    result = ask(api, h, q)
    summary, raw = table(api, h, result), table(api, h, result, 1)
    assert raw["source_tool"] == "demo_signals" and len(raw["rows"]) == 480
    assert summary["metadata"]["source_result_ids"] == [raw["result_id"]]
    intervals = [(r["started_at"][11:16], r["ended_at"][11:16], r["state"]) for r in summary["rows"]]
    assert ("10:15", "11:20", "Нет подачи") in intervals
    assert ("11:20", "12:00", "Нет циклов, причина неизвестна") in intervals
    assert ("12:20", "12:40", "Снижение скорости") in intervals
    assert ("14:05", "14:15", "Сбой канала датчика") in intervals
    assert raw["rows"][365]["sensor_cycles"] is None and raw["rows"][365]["plc_cycles"] == 2
    assert "480 из 480" in ask(api, h, "Проверь по минутам ночную смену")["text"]


def test_missing_signals_and_shift_gap_do_not_become_zero(api):
    h = session(api, "missing")
    signals = ask(api, h, "Проверь по минутам", "partial")
    assert "420 из 480" in signals["text"]
    assert len(table(api, h, signals, 1)["rows"]) == 420
    assert any("Пробел" in p["label"] and p["values"] == [60]
               for p in signals["publication"]["charts"][0]["points"])
    result = ask(api, h, FIVE, "partial")
    assert result["publication"]["charts"][0]["points"][-1]["values"] == [None, None]
    book = office(api, h, result, "xlsx")
    assert 'r="C13"' not in book["xl/worksheets/sheet1.xml"]
    assert "Неполные данные" in office(api, h, result, "docx")["word/document.xml"]


def test_mix_reverses_ranking_only_for_comparable_orders(api):
    h = session(api)
    reply = ask(api, h, MIX)
    assert "-25 шт/ч" in reply["text"]
    assert [r["values"] for r in reply["publication"]["charts"][0]["points"]] == [[74.5, 87], [89.5, 77]]
    assert len(table(api, h, reply, 1)["rows"]) == 12
    ask(api, h, MIX + " за 2026-12-11", "clarification")
    assert "96 шт." in ask(api, h, "Сравни S-102 и S-103 по выпуску")["text"]


@pytest.mark.parametrize(("case", "effects", "status"), [
    ("overlap", [8, 10, 12], "ok"), ("late", [0, 0, 0], "ok"), ("missing", [8, 10, None], "partial"),
])
def test_controlled_repair_effect(api, case, effects, status):
    h = session(api, case)
    result = ask(api, h, "Что изменилось после замены узла?", status)
    assert [row["effect_rate"] for row in table(api, h, result)["rows"]] == effects
    runs = table(api, h, result, 1)
    assert runs["source_tool"] == "demo_runs" and all(row["action_id"] == "R-17" for row in runs["rows"])
    assert ("Преимущество сохранялось" in result["text"]) == (case == "overlap")


def test_economics_break_even_and_context(api):
    h = session(api)
    result = ask(api, h, "Когда окупится ремонт?")
    assert "34 целых минут" in result["text"]
    values = {row["remaining_demand_qty"]: row["profit_delta"] for row in table(api, h, result)["rows"]}
    assert values[33] == -50 and values[34] == 100 and values[40] == 1000
    assert "-500 ₽" in ask(api, h, "А при спросе 30?")["text"]
    limited = ask(api, h, "А если мощность 20?")
    assert "Рост спроса не поможет" in limited["text"]
    assert table(api, h, limited, 1)["rows"][0]["remaining_demand_qty"] == 30
    assert "нулевой марже" in ask(api, h, "А маржа 0?")["text"]
    assert "от 0 шт." in ask(api, h, "А затраты 0?")["text"]


def test_compare_periods_keeps_units_separate(api):
    h = session(api)
    result = ask(api, h, "Сравни дневные смены S-102 за 2026-12-10 и 2026-12-11 на графике")
    charts = result["publication"]["charts"]
    assert [c["unit"] for c in charts] == ["шт.", "шт.", "%"]
    assert [c["points"][0]["values"] for c in charts] == [[960, 720], [16, 12], [1.64, 1.64]]


def test_presentation_does_not_replace_missing_metric_with_last_chart(api):
    h = session(api)
    result = ask(api, h, "Выгрузи план и факт за 5 смен в эксель")
    assert result["publication"]["formats"] == ["xlsx"]
    assert len(result["publication"]["charts"][0]["points"]) == 5
    assert ask(api, h, "Построй график температуры за 5 смен", "no_data")["publication"] is None
    limited = ask(api, h, "Построй график температуры и выпуска за пять смен", "partial")
    assert "нет измерений температуры" in limited["text"] and limited["publication"]["charts"]
    hourly = ask(api, h, "Построй график доли брака по часам 2026-12-11")
    view = hourly["publication"]["charts"][0]
    assert view["unit"] == "%" and view["points"][2]["values"] == [None]


def test_calculation_can_be_exported_without_rerunning_query(api):
    h = session(api)
    result = api.post("/api/calculations", headers=h, json={
        "name": "get_production_metrics",
        "arguments": {"last_n_shifts": 5, "group_by": ["shift", "machine"]},
    }).json()
    assert result["publication"]["charts"][0]["result_id"] == result["result_id"]
    assert ask(api, h, "Сохрани в Excel")["table_ids"] == [result["result_id"]]
    office(api, h, result, "xlsx")


def test_follow_suggested_window_and_missing_interval(api):
    h = session(api)
    result = ask(api, h, "Найди худшую смену S-102 за последние пять смен и разложи потери по часам")
    chart = result["publication"]["charts"][0]
    ledger = api.get("/api/tables/" + chart["result_id"], headers=h).json()
    window = ledger["metadata"]["summary"]["check_window"]
    assert window == "11:00–12:00"
    reply = ask(api, h, f"Проверь по минутам S-102 {ledger['period']} {window}")
    assert [r["duration_min"] for r in table(api, h, reply)["rows"]] == [20, 40]
    assert len(table(api, h, reply, 1)["rows"]) == 60 and "блокировки" in reply["text"]
    natural = ask(api, h, "Проверь по минутам с 11:00 до 12:00")
    assert table(api, h, natural)["rows"] == table(api, h, reply)["rows"]
    gap = ask(api, session(api, "missing"), "Проверь по минутам с 11:00 до 12:00", "no_data")
    assert "S-102" in gap["text"] and "11:00–12:00" in gap["text"] and "ПЛК" in gap["text"]
    ask(api, h, "Проверь по минутам с 11:00 до 19:00", "no_data")
    assert "R-18" in ask(api, h, "Проверь ремонт R-18")["text"]


def test_minute_window_after_midnight():
    from datetime import datetime
    from backend.analytics.studies import signal_window

    start, stop = datetime(2026, 12, 10, 20), datetime(2026, 12, 11, 4)
    a, b = signal_window(start, stop, "23:55", "00:20")
    assert (b - a).total_seconds() == 25 * 60
    assert signal_window(start, stop, "00:00", "01:00")[0].date() == stop.date()
