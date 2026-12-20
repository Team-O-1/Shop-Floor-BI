from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints

from backend.demo_data import DEMO_DATE, DemoCase
from backend.llm.contracts import Fact, ToolResult, TraceEvent
from backend.rag.models import RagChunk
from backend.runtime import Engine

Assumption = Annotated[float, Field(ge=0, le=1_000_000_000)]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class SessionInput(InputModel):
    workspace: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")] | None = None
    dataset: DemoCase = "overlap"


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    engine: Engine
    data_origin: Literal["synthetic_demo"] = "synthetic_demo"
    dataset_version: int
    timezone: str


class DatasetResponse(BaseModel):
    id: DemoCase
    label: str
    shift_date: date


class SessionResponse(BaseModel):
    session_token: str
    dataset: DemoCase


class SourceResponse(RagChunk):
    relation: Literal["current_event", "historical_analogue", "reference"]
    data_origin: Literal["synthetic_demo"] = "synthetic_demo"


class QuestionInput(InputModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8_000)]


class InvestigationInput(InputModel):
    machine_code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] = "S-102"
    shift_date: date = DEMO_DATE
    shift_type: Literal["day", "night"] = "day"
    recovery_minutes: float | None = Field(default=None, ge=0, le=1440)
    good_units_per_hour: Assumption | None = None
    downstream_capacity_qty: Assumption | None = None
    remaining_demand_qty: Assumption | None = None
    margin_per_unit: Assumption | None = None
    implementation_cost: Assumption | None = None

    def tool_arguments(self) -> dict[str, JsonValue]:
        return {
            key: value for key, value in self.model_dump(mode="json").items()
            if key in self.model_fields_set or key in {"machine_code", "shift_date", "shift_type"}
        }


class CalculationInput(InputModel):
    name: Literal[
        "get_production_metrics", "calculate_table", "compare_periods",
        "run_what_if_scenario", "query_production_metrics",
    ]
    arguments: dict[str, JsonValue]


class ChartPoint(BaseModel):
    label: str
    values: list[int | float | None]
    row: int


class ChartView(BaseModel):
    title: str
    unit: str
    series: list[str]
    keys: list[str]
    result_id: str
    points: list[ChartPoint]


class Publication(BaseModel):
    id: str
    title: str
    charts: list[ChartView]
    formats: list[Literal["xlsx", "docx", "pdf", "pptx"]]
    expanded: bool
    checks: list[str] = Field(default_factory=list)


class CalculationResponse(ToolResult):
    publication: Publication | None = None


class QueryResponse(BaseModel):
    publication: Publication | None = None
    status: Literal["ok", "clarification", "partial", "no_data", "error"]
    text: str
    facts: tuple[Fact, ...]
    trace: tuple[TraceEvent, ...]
    source_ids: tuple[str, ...]
    table_ids: tuple[str, ...]
    notes: tuple[str, ...]
    engine: Engine
    answer_source: Literal["model", "tool"] | None = None
    dataset: DemoCase
    data_origin: Literal["synthetic_demo", "uploaded", "personal"] = "synthetic_demo"
