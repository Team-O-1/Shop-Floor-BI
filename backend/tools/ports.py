from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
import math
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from backend.llm.contracts import ToolContext
from backend.rag.models import RagFilters, RagSearchResult


class ToolContract(BaseModel):
    """Base contract for all immutable Block 4 tool and port models."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


def normalize_json_value(value: Any) -> JsonValue:
    """Convert common DB/Python scalar types into strict JSON-safe values."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite float value is not allowed")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Non-finite Decimal value is not allowed")
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): normalize_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize_json_value(item) for item in value]
    raise TypeError(f"Unsupported value type for JSON serialization: {type(value).__name__}")


def normalize_table_rows(rows: Sequence[Mapping[str, Any]]) -> tuple[dict[str, JsonValue], ...]:
    """Normalize a sequence of row mappings into JSON-safe dictionaries."""
    normalized: list[dict[str, JsonValue]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise TypeError("Each table row must be a mapping")
        normalized.append({str(key): normalize_json_value(val) for key, val in row.items()})
    return tuple(normalized)


class StoredResultTable(ToolContract):
    """Tabular rows stored on the gateway side under a deterministic result_id."""

    result_id: str = Field(min_length=1)
    columns: tuple[str, ...] = ()
    rows: tuple[dict[str, JsonValue], ...] = ()
    period: str = ""
    source_tool: str = ""
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("rows", mode="before")
    @classmethod
    def _normalize_rows(cls, value: Any) -> Any:
        if value is None:
            return ()
        return normalize_table_rows(value)

    @field_validator("metadata", mode="before")
    @classmethod
    def _normalize_metadata(cls, value: Any) -> Any:
        if value is None:
            return {}
        if isinstance(value, Mapping):
            return {str(key): normalize_json_value(item) for key, item in value.items()}
        return value


class DatabaseQueryResult(ToolContract):
    """Normalized read-only query result returned by DatabasePort."""

    columns: tuple[str, ...] = ()
    rows: tuple[dict[str, JsonValue], ...] = ()
    row_count: int = Field(default=0, ge=0)
    execution_time_ms: float = Field(default=0.0, ge=0.0)
    is_mocked: bool = False
    truncated: bool = False

    @model_validator(mode="before")
    @classmethod
    def _populate_row_count(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            payload = dict(data)
            if "row_count" not in payload and isinstance(payload.get("rows"), Sequence):
                payload["row_count"] = len(payload["rows"])
            return payload
        return data

    @field_validator("rows", mode="before")
    @classmethod
    def _normalize_rows(cls, value: Any) -> Any:
        if value is None:
            return ()
        return normalize_table_rows(value)


class MetricMetadata(ToolContract):
    """Metric specification exposed by the Block 3 semantic layer."""

    name: str = Field(min_length=1)
    formula_sql: str = ""
    description: str = ""
    unit: str = ""


class SchemaSnapshot(ToolContract):
    """Read-only snapshot of tables, metrics, and business rules from SemanticLayer."""

    tables: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    metrics: dict[str, MetricMetadata] = Field(default_factory=dict)
    business_rules: tuple[str, ...] = ()


class AnalyticsMetricItem(ToolContract):
    """Single computed analytical output metric or finding returned by Block 5."""

    key: str = Field(min_length=1)
    label: str = Field(min_length=1)
    value: str | int | float | bool | None
    unit: str = ""
    source_ids: tuple[str, ...] = ()


class AnalyticsOutput(ToolContract):
    """Structured output returned by Block 5 analytical operations."""

    status: Literal["ok", "no_data", "incomplete", "failed"] = "ok"
    items: tuple[AnalyticsMetricItem, ...] = ()
    columns: tuple[str, ...] = ()
    rows: tuple[dict[str, JsonValue], ...] = ()
    period: str = ""
    notes: tuple[str, ...] = ()

    @field_validator("rows", mode="before")
    @classmethod
    def _normalize_rows(cls, value: Any) -> Any:
        if value is None:
            return ()
        return normalize_table_rows(value)


class KnowledgeBasePort(Protocol):
    """Port to Block 2 domain search service over the shop-floor knowledge base."""

    def search_docs(
        self,
        query: str,
        top_k: int = 5,
        filters: RagFilters | Mapping[str, Any] | None = None,
        scope_ids: Sequence[str] = (),
    ) -> RagSearchResult:
        ...


class DatabasePort(Protocol):
    """Port to Block 3 read-only SQL execution and semantic layer metadata."""

    def execute_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        allowed_tables: Sequence[str] = (),
        limit: int | None = None,
    ) -> DatabaseQueryResult:
        ...

    def get_schema_snapshot(self) -> SchemaSnapshot:
        ...


class ResultStorePort(Protocol):
    """Read-only port to tabular rows stored by result_id on the SqlToolGateway side."""

    def get_result(
        self,
        result_id: str,
        *,
        context: ToolContext | None = None,
    ) -> StoredResultTable | None:
        ...


class ResultStoreWriterPort(ResultStorePort, Protocol):
    """Extended result store port allowing query/derived tools to persist rows by result_id."""

    def save_result(
        self,
        table: StoredResultTable,
        *,
        context: ToolContext | None = None,
    ) -> None:
        ...


class AnalyticsPort(Protocol):
    """Port to Block 5 analytical and scenario computation engine."""

    def calculate_table(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...

    def compare_periods(
        self,
        baseline: StoredResultTable,
        current: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...

    def diagnose_anomalies(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...

    def join_results(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...

    def transform_table(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...

    def detect_anomalies(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...

    def forecast_shift_output(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...

    def run_what_if_scenario(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...

    def compare_scenarios(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...

    def find_bottleneck(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...

    def evaluate_action_effect(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        ...


class IncidentActionCreate(ToolContract):
    """Input payload for recording a shop-floor foreman corrective action card."""

    incident_id: str = Field(min_length=1, max_length=64)
    action_type: Literal[
        "repair",
        "adjustment",
        "reallocation",
        "maintenance",
        "material_check",
        "escalation",
        "other",
    ]
    action_description: str = Field(min_length=1, max_length=500)
    performed_by: str = Field(min_length=1, max_length=120)
    machine_code: str | None = None
    expected_effect: str = ""
    new_incident_status: Literal["open", "in_progress", "mitigated", "closed"] | None = None
    applied_at: str | None = None


class IncidentActionRecord(ToolContract):
    """Persisted foreman action card returned by IncidentActionWritePort."""

    action_id: str = Field(min_length=1)
    incident_id: str = Field(min_length=1)
    action_type: str = Field(min_length=1)
    action_description: str = Field(min_length=1)
    performed_by: str = Field(min_length=1)
    applied_at: str = Field(min_length=1)
    machine_code: str | None = None
    line_code: str | None = None
    workshop_name: str | None = None
    incident_status: str = ""
    expected_effect: str = ""
    is_mocked: bool = False


class IncidentActionWritePort(Protocol):
    """Port to Block 3 persistence for recording foreman corrective action cards."""

    def record_incident_action(
        self,
        action: IncidentActionCreate,
        *,
        context: ToolContext,
    ) -> IncidentActionRecord:
        ...
