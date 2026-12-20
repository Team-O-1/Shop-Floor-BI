import json
import sqlite3

from fastapi.testclient import TestClient
import pytest

from backend.demo_data import seed_demo
from backend.llm.contracts import ProviderReply, SqlCandidate, SqlRequest, ToolCall, ToolContext
from backend.llm.ports import RegistryToolGateway
from backend.main import create_app
from backend.storage import SqliteDatabase, SqliteResultStore
from backend.tools.sql.semantic_layer import SemanticLayer
from backend.tools.sql.sql_executor import SqlExecutor
from backend.tools.sql.sql_validator import SqlValidator
from backend.tools.sql_tool import SqlQueryTool


class SqlScenarioProvider:
    def __init__(self) -> None:
        self.generated = []
        self.closed = False

    def complete(self, request):
        properties = request.output_schema["properties"]
        payload = json.loads(request.prompt.split("\nИнструменты: ", 1)[0])
        if "mode" in properties:
            output = {"mode": "diagnose"}
        elif "action" in properties:
            output = {"action": self.next_action(payload)}
        elif "sql" in properties:
            columns = payload["expected_columns"]
            self.generated.append(columns)
            sql = (
                "SELECT SUM(actual_qty) AS actual_qty FROM production_metrics "
                "WHERE shift_id = :shift AND machine_id = :machine"
                if columns == ["actual_qty"] else
                "SELECT duration_min FROM downtime_events WHERE shift_id = :shift AND machine_id = :machine"
            )
            output = {"sql": sql, "parameters": ["shift", "machine"], "columns": columns}
        else:
            output = {"sections": [{"kind": "summary", "fact_ids": [fact["fact_id"] for fact in payload["facts"]]}]}
        return ProviderReply(text=json.dumps(output))

    def close(self):
        self.closed = True

    @staticmethod
    def next_action(state):
        observations = state["observations"]
        if not observations:
            column = "actual_qty"
        elif len(observations) == 1 and "actual_qty=720" == observations[0]["result"]["facts"][1]["value"]:
            column = "duration_min"
        else:
            return {"kind": "finish", "fact_ids": []}
        shift = 12 if "днев" in state["question"].lower() else 11
        return {
            "kind": "call_tool", "tool": "query_production_metrics", "arguments": {
                "question": f"Значение {column} для смены {shift}", "expected_columns": [column],
                "allowed_parameters": ["shift", "machine"], "params": {"shift": shift, "machine": 1},
            },
        }


@pytest.mark.parametrize(("question", "expected"), [
    ("Почему отстала дневная смена?", [{"actual_qty": 720}, {"duration_min": 65}]),
    ("Почему отстала ночная смена?", [{"actual_qty": 960}]),
])
def test_sql_agent_follows_sql_observations_and_exposes_bound_tables(question, expected):
    provider = SqlScenarioProvider()
    with TestClient(create_app(provider=provider)) as client:
        token = client.post("/api/sessions", json={}).json()["session_token"]
        headers = {"X-Session-Token": token}
        result = client.post("/api/query", json={"question": question}, headers=headers).json()
        assert result["status"] == "ok", result
        assert provider.generated == [list(row) for row in expected]
        tables = [client.get(f"/api/tables/{rid}", headers=headers).json() for rid in result["table_ids"]]
        assert [table["rows"][0] for table in tables] == expected
        assert all(table["metadata"]["data_origin"] == "synthetic_demo" for table in tables)
        result = client.post("/api/calculations", headers=headers, json={
            "name": "query_production_metrics", "arguments": {
                "question": "Сколько минут простоя в смене 12?", "expected_columns": ["duration_min"],
                "allowed_parameters": ["shift", "machine"], "params": {"shift": 12, "machine": 1},
            },
        }).json()
        assert result["status"] == "ok"
        assert client.get(
            f"/api/tables/{result['result_id']}", headers=headers,
        ).json()["rows"] == [{"duration_min": 65}]
    assert provider.closed


@pytest.mark.parametrize(("sql", "scope", "expected"), [
    ("SELECT actual_qty FROM production_metrics WHERE id < 0", (), "no_data"),
    ("SELECT nonexistent FROM production_metrics", (), "failed"),
    ("SELECT actual_qty FROM production_metrics", ("S-101",), "forbidden"),
    ("SELECT actual_qty FROM production_metrics", (), "incomplete"),
])
def test_sql_status_from_real_sqlite(tmp_path, sql, scope, expected):
    class Generator:
        called = False

        def generate(self, request):
            self.called = True
            return SqlCandidate(sql=sql, parameters=(), columns=())

    path = tmp_path / "demo.sqlite"
    seed_demo(path, "overlap")
    semantic = SemanticLayer()
    db = SqliteDatabase(path, semantic)
    store = SqliteResultStore(tmp_path / "results.sqlite", "overlap")
    generator = Generator()
    gateway = RegistryToolGateway()
    gateway.register(SqlQueryTool(
        semantic_layer=semantic, sql_generator=generator, sql_request_cls=SqlRequest,
        sql_validator=SqlValidator(), sql_executor=db.executor(("production_metrics",), limit=5),
        result_store=store,
    ))
    context = ToolContext(run_id="r", principal_id="tester", scope_ids=scope)
    call = ToolCall(name="query_production_metrics", arguments={"question": "Проверка статуса запроса"})
    result = gateway.execute(call, context)
    assert result.status == expected, result
    assert generator.called == (not scope)
    table = store.get_result(result.result_id, context=context)
    if expected == "incomplete":
        assert table is not None and table.metadata["truncated"]
        assert len(table.rows) == 5
    else:
        assert table is None


def test_sqlite_port_enforces_read_only_and_table_boundaries(tmp_path):
    path = tmp_path / "demo.sqlite"
    seed_demo(path, "overlap")
    executor = SqliteDatabase(path, SemanticLayer()).executor(("production_metrics",))
    assert executor.execute("SELECT COUNT(*) AS n FROM production_metrics")["rows"] == [{"n": 1584}]
    assert not executor.execute("SELECT COUNT(*) FROM machines")["ok"]
    assert not executor.execute("UPDATE production_metrics SET actual_qty = 1")["ok"]
    assert executor.execute(
        "SELECT actual_qty FROM production_metrics WHERE id = :id", {"id": 1}
    )["rows"] == [{"actual_qty": 120}]


def test_sql_connection_failure_becomes_failed_result(tmp_path):
    executor = SqlExecutor(lambda: sqlite3.connect(f"{(tmp_path / 'missing').as_uri()}?mode=ro", uri=True))
    assert executor.execute("SELECT 1")["ok"] is False
