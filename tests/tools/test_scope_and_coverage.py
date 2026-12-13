from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from backend.llm.contracts import ToolContext
from backend.tools import (
    DatabaseQueryResult,
    SchemaSnapshot,
    ScopeHierarchyEntry,
    ScopeRequest,
    check_data_coverage,
    load_scope_hierarchy,
    resolve_scope,
)

HIERARCHY = (
    ScopeHierarchyEntry(
        machine_code="S-101",
        line_code="L-A",
        workshop_code="WS-A",
        workshop_name="Участок А",
    ),
    ScopeHierarchyEntry(
        machine_code="S-102",
        line_code="L-A",
        workshop_code="WS-A",
        workshop_name="Участок А",
    ),
    ScopeHierarchyEntry(
        machine_code="S-204",
        line_code="L-B",
        workshop_code="WS-B",
        workshop_name="Участок Б",
    ),
)


class _StubDatabase:
    def __init__(self, tables: dict[str, tuple[str, ...]], rows: Sequence[dict[str, Any]]) -> None:
        self._tables = tables
        self._rows = list(rows)
        self.queries_executed = 0

    def execute_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        allowed_tables: Sequence[str] = (),
        limit: int | None = None,
    ) -> DatabaseQueryResult:
        self.queries_executed += 1
        return DatabaseQueryResult(
            columns=tuple(self._rows[0].keys()) if self._rows else (),
            rows=self._rows,
            row_count=len(self._rows),
        )

    def get_schema_snapshot(self) -> SchemaSnapshot:
        return SchemaSnapshot(tables=self._tables)


def test_resolve_scope_unrestricted_passes_request_filters() -> None:
    ctx = ToolContext(run_id="r1", principal_id="u1", scope_ids=())
    resolved = resolve_scope(
        ctx,
        {"workshop_name": " Участок А ", "machine_code": "S-102", "shift_type": "night"},
    )
    assert resolved.allowed is True
    assert resolved.unrestricted is True
    assert resolved.workshop_names == ("Участок А",)
    assert resolved.machine_codes == ("S-102",)
    assert resolved.shift_type == "night"


def test_resolve_scope_without_hierarchy_checks_direct_boundaries() -> None:
    machine_ctx = ToolContext(run_id="r1", principal_id="u1", scope_ids=("S-102", "S-103"))

    allowed_res = resolve_scope(machine_ctx, ScopeRequest(machine_code="s-102"))
    assert allowed_res.allowed is True
    assert allowed_res.machine_codes == ("s-102",)

    denied_res = resolve_scope(machine_ctx, ScopeRequest(machine_code="S-204"))
    assert denied_res.allowed is False

    default_res = resolve_scope(machine_ctx)
    assert default_res.allowed is True
    assert default_res.machine_codes == ("S-102", "S-103")

    workshop_ctx = ToolContext(run_id="r1", principal_id="u1", scope_ids=("Участок А",))
    denied_ws = resolve_scope(workshop_ctx, ScopeRequest(workshop_name="Участок Б"))
    assert denied_ws.allowed is False

    cross_level = resolve_scope(workshop_ctx, ScopeRequest(machine_code="S-102"))
    assert cross_level.allowed is True
    assert cross_level.workshop_names == ("Участок А",)
    assert cross_level.machine_codes == ("S-102",)

    line_ctx = ToolContext(run_id="r1", principal_id="u1", scope_ids=("L-A",))
    assert resolve_scope(line_ctx, ScopeRequest(line_code="L-B")).allowed is False
    assert resolve_scope(line_ctx, ScopeRequest(line_code="L-A")).allowed is True


def test_resolve_scope_with_hierarchy_handles_parent_and_child_scopes() -> None:
    ws_ctx = ToolContext(run_id="r1", principal_id="u1", scope_ids=("WS-A",))

    res_s102 = resolve_scope(ws_ctx, ScopeRequest(machine_code="S-102"), hierarchy=HIERARCHY)
    assert res_s102.allowed is True
    assert res_s102.machine_codes == ("S-102",)
    assert res_s102.line_codes == ("L-A",)
    assert res_s102.workshop_names == ("Участок А",)

    res_s204 = resolve_scope(ws_ctx, ScopeRequest(machine_code="S-204"), hierarchy=HIERARCHY)
    assert res_s204.allowed is False

    single_machine_ctx = ToolContext(run_id="r1", principal_id="u1", scope_ids=("S-102",))
    narrowed_ws = resolve_scope(
        single_machine_ctx,
        ScopeRequest(workshop_name="Участок А"),
        hierarchy=HIERARCHY,
    )
    assert narrowed_ws.allowed is True
    assert narrowed_ws.machine_codes == ("S-102",)

    wrong_ws = resolve_scope(
        single_machine_ctx,
        ScopeRequest(workshop_name="Участок Б"),
        hierarchy=HIERARCHY,
    )
    assert wrong_ws.allowed is False


def test_resolve_scope_can_load_hierarchy_from_database_port() -> None:
    db = _StubDatabase(
        tables={
            "machines": ("machine_id", "machine_code", "line_id", "workshop_id"),
            "lines": ("line_id", "line_code"),
            "workshops": ("workshop_id", "workshop_code", "workshop_name"),
        },
        rows=[
            {"machine_code": "S-102", "line_code": "L-A", "workshop_code": "WS-A", "workshop_name": "Участок А"},
            {"machine_code": "S-204", "line_code": "L-B", "workshop_code": "WS-B", "workshop_name": "Участок Б"},
        ],
    )
    ctx = ToolContext(run_id="r1", principal_id="u1", scope_ids=("L-A",))

    resolved = resolve_scope(ctx, ScopeRequest(machine_code="S-102"), db=db, fetch_hierarchy=True)
    assert db.queries_executed == 1
    assert resolved.allowed is True
    assert resolved.machine_codes == ("S-102",)

    empty_db = _StubDatabase(tables={"production_metrics": ("id",)}, rows=[])
    assert load_scope_hierarchy(empty_db) == ()
    assert empty_db.queries_executed == 0


def test_check_data_coverage_detects_no_data_incomplete_and_mocked() -> None:
    empty = DatabaseQueryResult(columns=("machine_code",), rows=(), is_mocked=False)
    empty_cov = check_data_coverage(empty, expected_entities=("S-101", "S-102"))
    assert empty_cov.status == "no_data"
    assert empty_cov.is_complete is False
    assert empty_cov.missing_entities == ("S-101", "S-102")

    mocked_ok = DatabaseQueryResult(
        columns=("shift_name", "machine_code", "planned_qty", "actual_qty"),
        rows=[
            {"shift_name": "Смена 1", "machine_code": "S-101", "planned_qty": 1000, "actual_qty": 960},
            {"shift_name": "Смена 2", "machine_code": "S-102", "planned_qty": 1000, "actual_qty": 720},
        ],
        is_mocked=True,
    )
    ok_cov = check_data_coverage(
        mocked_ok,
        limit=10,
        entity_field="machine_code",
        expected_entities=("s-101", "S-102"),
        period_field="shift_name",
        expected_periods=("Смена 1", "Смена 2"),
        required_fields=("planned_qty", "actual_qty"),
    )
    assert ok_cov.status == "ok"
    assert ok_cov.is_complete is True
    assert ok_cov.is_mocked is True
    assert any("mock" in note for note in ok_cov.notes)

    limited_cov = check_data_coverage(mocked_ok, limit=2)
    assert limited_cov.status == "incomplete"
    assert limited_cov.truncated is True

    partial_rows = DatabaseQueryResult(
        columns=("shift_name", "machine_code", "planned_qty", "actual_qty"),
        rows=[
            {"shift_name": "Смена 1", "machine_code": "S-101", "planned_qty": 1000, "actual_qty": None},
        ],
    )
    partial_cov = check_data_coverage(
        partial_rows,
        entity_field="machine_code",
        expected_entities=("S-101", "S-102"),
        period_field="shift_name",
        expected_periods=("Смена 1", "Смена 2"),
        required_fields=("planned_qty", "actual_qty"),
    )
    assert partial_cov.status == "incomplete"
    assert partial_cov.missing_entities == ("S-102",)
    assert partial_cov.missing_periods == ("Смена 2",)
    assert partial_cov.null_metric_rows == 1
