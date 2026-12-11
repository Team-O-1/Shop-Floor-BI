from __future__ import annotations

from backend.tools.analytics import (
    CalculateTableTool,
    ComparePeriodsTool,
    DetectAnomaliesTool,
    DiagnoseAnomaliesTool,
    ForecastShiftOutputTool,
    JoinResultsTool,
    TransformTableTool,
)
from backend.tools.base import DEFAULT_MAX_RESULT_CHARS, BaseTool
from backend.tools.db_queries import (
    DescribeMetricTool,
    GetDowntimeEventsTool,
    GetEventTimelineTool,
    GetProductionMetricsTool,
    GetShopFloorReferenceTool,
)
from backend.tools.knowledge import SearchDocsTool
from backend.tools.ports import (
    AnalyticsPort,
    DatabasePort,
    KnowledgeBasePort,
    ResultStorePort,
)
from backend.tools.registry import ToolRegistry


def build_default_tools(
    *,
    kb: KnowledgeBasePort | None = None,
    db: DatabasePort | None = None,
    result_store: ResultStorePort | None = None,
    analytics: AnalyticsPort | None = None,
    max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
) -> tuple[BaseTool, ...]:
    """Instantiate the Step 2.2 Block 4 tools for the provided Block 2/3/5 ports."""
    if analytics is not None and result_store is None:
        raise ValueError("result_store is required when analytics port is provided")

    tools: list[BaseTool] = []
    if kb is not None:
        tools.append(SearchDocsTool(kb, db=db, max_result_chars=max_result_chars))

    if db is not None:
        tools.extend(
            (
                GetProductionMetricsTool(
                    db, result_store=result_store, max_result_chars=max_result_chars
                ),
                GetDowntimeEventsTool(
                    db, result_store=result_store, max_result_chars=max_result_chars
                ),
                GetShopFloorReferenceTool(
                    db, result_store=result_store, max_result_chars=max_result_chars
                ),
                GetEventTimelineTool(
                    db, result_store=result_store, max_result_chars=max_result_chars
                ),
                DescribeMetricTool(db, max_result_chars=max_result_chars),
            )
        )

    if analytics is not None and result_store is not None:
        tools.extend(
            (
                CalculateTableTool(
                    result_store, analytics, max_result_chars=max_result_chars
                ),
                ComparePeriodsTool(
                    result_store, analytics, max_result_chars=max_result_chars
                ),
                JoinResultsTool(
                    result_store, analytics, max_result_chars=max_result_chars
                ),
                TransformTableTool(
                    result_store, analytics, max_result_chars=max_result_chars
                ),
                DiagnoseAnomaliesTool(
                    result_store, analytics, max_result_chars=max_result_chars
                ),
                DetectAnomaliesTool(
                    result_store, analytics, max_result_chars=max_result_chars
                ),
                ForecastShiftOutputTool(
                    result_store, analytics, max_result_chars=max_result_chars
                ),
            )
        )

    return tuple(tools)


def build_default_registry(
    *,
    kb: KnowledgeBasePort | None = None,
    db: DatabasePort | None = None,
    result_store: ResultStorePort | None = None,
    analytics: AnalyticsPort | None = None,
    max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
) -> ToolRegistry:
    """Create and validate a ToolRegistry populated with all available Step 2.2 tools."""
    tools = build_default_tools(
        kb=kb,
        db=db,
        result_store=result_store,
        analytics=analytics,
        max_result_chars=max_result_chars,
    )
    return ToolRegistry(tools, max_result_chars=max_result_chars)


__all__ = ["build_default_registry", "build_default_tools"]
