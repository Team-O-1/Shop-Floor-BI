from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from backend.tools.ports import StoredResultTable
from ..schemas import InputModel, QueryResponse

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60,
                                        pattern=r"^[\p{L}\p{N} _.,()–-]+$")]
Format = Literal["xlsx", "docx", "pdf", "pptx"]
CHART_KEYS = {
    "loss": "residual_qty", "output": "actual_qty", "quality": "defect_qty",
    "rate": "defect_rate_pct", "deviation": "plan_deviation_pct",
}


class Template(InputModel):
    name: Name
    machine: str = Field(default="S-102", pattern=r"^S-\d{3}$")
    shift: Literal["all", "night", "day"] = "all"
    metric: Literal["loss", "output", "quality", "rate", "deviation"] = "loss"
    formats: tuple[Format, ...] = Field(default=("xlsx", "docx"), min_length=1, max_length=4)
    layout: Literal["daily", "summary", "quality", "equipment", "finance", "meeting", "engineering"] = "daily"
    custom: bool = False
    gap_pct: float = Field(default=5, ge=0, le=100)
    defects_pct: float = Field(default=3, ge=0, le=100)
    stop_min: int = Field(default=30, ge=0, le=1440)


class Decision(InputModel):
    name: Name
    after: str = Field(pattern=r"^[a-f0-9]{32}$")


class RunTemplate(InputModel):
    day: date | None = None
    shift: Literal["day", "night"] | None = None


class Switch(InputModel):
    enabled: bool


class Packet(BaseModel):
    response: QueryResponse
    tables: list[StoredResultTable]

    def get(self, name):
        return next((t for t in self.tables if t.source_tool == name), None)
