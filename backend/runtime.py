from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from typing import Literal
from uuid import uuid4

from pydantic import JsonValue

from backend.analytics.calculations import ShopFloorCalculations
from backend.analytics.investigation import (
    DemoDowntimeTool, InvestigateAndSimulateTool, InvestigateShiftTool, ShiftHoursTool, WindowQualityTool,
)
from backend.analytics.shifts.losses import ReconcileLossesTool
from backend.analytics.studies import ProductionStudy, RUNS, SIGNALS
from backend.analytics.shifts.shopfloor_kpis import ShopfloorKPIs
from backend.demo_data import DEMO_CASES, DemoCase, seed_demo
from backend.llm.contracts import Checkpoint, Intent, ToolCall, ToolContext
from backend.llm.factory import LLMModule, build_llm_module, build_provider
from backend.llm.ports import LLMProvider, RegistryToolGateway
from backend.llm.settings import LLMSettings
from backend.rag.chunker import load_knowledge_base
from backend.rag.models import RagChunk
from backend.rag.service import KnowledgeBaseService
from backend.sql_gateway import build_sql_tool
from backend.storage import SqliteDatabase, SqliteResultStore
from backend.tools.analytics import CalculateTableTool, ComparePeriodsTool, DiagnoseAnomaliesTool, RunWhatIfScenarioTool
from backend.tools.base import DEFAULT_MAX_RESULT_CHARS
from backend.tools.db_queries import GetProductionMetricsTool
from backend.tools.knowledge import SearchDocsTool
from backend.tools.registry import ToolRegistry
from backend.tools.sql.semantic_layer import DEFAULT_TABLES, SemanticLayer

ROOT = Path(__file__).resolve().parents[1]
LOGGER = logging.getLogger(__name__)
Engine = Literal["demo", "ollama", "gigachat"]


@dataclass
class Session:
    token: str
    dataset: DemoCase
    lock: Lock = field(default_factory=Lock)
    scope_ids: tuple[str, ...] = ()
    checkpoint: Checkpoint | None = None
    previous: dict[str, JsonValue] = field(default_factory=dict)
    production_report: ToolCall | None = None
    dialogue: str = ""
    last_report: str = ""
    last_question: str = ""
    pending_question: str = ""
    workspace: str = ""
    progress: list[str] = field(default_factory=list)
    uploads: dict = field(default_factory=dict)
    study: dict = field(default_factory=dict)
    last_access: float = field(default_factory=monotonic)

    def context(self) -> ToolContext:
        return ToolContext(run_id=uuid4().hex, principal_id="local_demo", session_id=self.token,
                           scope_ids=self.scope_ids)


@dataclass
class Dataset:
    database: SqliteDatabase
    store: SqliteResultStore
    gateway: RegistryToolGateway
    kb: KnowledgeBaseService
    current_doc_id: str
    llm: LLMModule | None = None

    def find_source(self, source_id: str) -> RagChunk | None:
        return next((item for item in self.kb.chunks if source_id in (item.chunk_id, item.doc_id)), None)


class Runtime:
    def __init__(
        self, root: Path, stack: ExitStack, settings: LLMSettings | None, provider: LLMProvider | None,
    ) -> None:
        self.engine: Engine = settings.provider if settings else "demo"
        self.agent_first = bool(settings and settings.agent_first)
        self.sessions: dict[str, Session] = {}
        self.lock = Lock()
        docs = load_knowledge_base(ROOT / "data" / "knowledge_base")
        self.datasets = {}
        if settings and provider is None:
            provider = build_provider(settings, LOGGER)
            stack.callback(provider.close)
        for case in DEMO_CASES:
            path = root / f"{case}.sqlite"
            current = seed_demo(path, case)
            kb = KnowledgeBaseService.from_documents((*docs, current))
            self.datasets[case] = self._build_dataset(path, case, kb, current.doc_id, settings, provider)

    @staticmethod
    def _build_dataset(path, case, kb, current_doc_id, settings, provider) -> Dataset:
        semantic = SemanticLayer(tables={
            **DEFAULT_TABLES,
            "demo_runs": RUNS, "demo_signals": SIGNALS, "demo_run_calendar": ["shift_date", "end_time"],
            "demo_commitments": [
                "order_code", "machine_id", "shift_id", "product_code", "due_at", "ordered_qty",
                "penalty_rate", "status",
            ],
            "demo_support": [
                "shift_id", "machine_id", "resource", "product_code", "available_at", "available_until",
                "lead_min", "supply_limit", "rate_per_hour", "activation_cost", "clearance", "base_machine_id",
            ],
            "demo_action_history": [
                "case_id", "machine_id", "product_code", "operating_mode", "shift_type", "symptom",
                "action_description", "applied_at", "shift_date", "position", "hours", "good_qty",
            ],
            "demo_hourly_plan": [
                "machine_id", "shift_id", "starts_at", "ends_at", "planned_qty", "product_code", "operating_mode",
            ],
            "demo_condition": ["machine_id", "assessed_at", "vibration", "alarm_count", "observed_until",
                               "failed_next_shift"],
            "demo_event_sources": ["event_id", "doc_id"],
            "demo_machine_states": ["machine_id", "shift_id", "started_at", "ended_at", "state"],
        })
        db = SqliteDatabase(path, semantic)
        store = SqliteResultStore(path.with_suffix(".results.sqlite"), case)
        size = settings.limits.max_result_chars if settings else DEFAULT_MAX_RESULT_CHARS
        gateway = RegistryToolGateway(max_result_chars=size)
        analytics = ShopFloorCalculations()
        production = GetProductionMetricsTool(db, result_store=store, max_result_chars=size)
        knowledge = SearchDocsTool(kb, db=db, max_result_chars=size)
        investigate = InvestigateShiftTool(gateway, store, max_result_chars=size)
        simulate = InvestigateAndSimulateTool(gateway, store, max_result_chars=size)
        events = DemoDowntimeTool(db, result_store=store, max_result_chars=size)
        compare = ComparePeriodsTool(store, analytics, max_result_chars=size)
        calculate = CalculateTableTool(store, analytics, max_result_chars=size)
        study = ProductionStudy(db, store, gateway, max_result_chars=size)
        kpis = ShopfloorKPIs(db, store, gateway, max_result_chars=size)
        gateway.registry.register_many((
            study, kpis,
            production, knowledge, investigate, simulate,
            events,
            ShiftHoursTool(db, store, max_result_chars=size),
            ReconcileLossesTool(db, store, max_result_chars=size),
            WindowQualityTool(store, max_result_chars=size),
            calculate, compare,
            DiagnoseAnomaliesTool(store, analytics, max_result_chars=size),
            RunWhatIfScenarioTool(store, analytics, max_result_chars=size),
        ))
        dataset = Dataset(db, store, gateway, kb, current_doc_id)
        if settings:
            model_registry = ToolRegistry(
                (investigate, simulate, production, knowledge, events, calculate, compare, study, kpis),
                max_result_chars=size,
            )
            model_gateway = RegistryToolGateway(model_registry, max_result_chars=size)
            llm = build_llm_module(
                settings, model_gateway, logger=LOGGER, provider=provider,
                terminal_tools=(frozenset() if settings.agent_first
                                else frozenset({investigate.name, simulate.name, study.name})),
            )
            sql_tool = build_sql_tool(semantic, db, llm.sql_generator, store, max_result_chars=size)
            model_gateway.register(sql_tool)
            gateway.register(sql_tool)
            dataset.llm = llm
        return dataset

    def new_session(self, case: DemoCase) -> Session | None:
        with self.lock:
            for token, session in list(self.sessions.items()):
                if monotonic() - session.last_access > 8 * 3_600 and not session.lock.locked():
                    self.datasets[session.dataset].store.delete_session(session.context())
                    del self.sessions[token]
            if len(self.sessions) >= 256:
                return None
            session = Session(token=uuid4().hex, dataset=case)
            self.sessions[session.token] = session
            return session

    def find_session(self, token: str) -> Session | None:
        with self.lock:
            session = self.sessions.get(token)
            if session is None or monotonic() - session.last_access > 8 * 3_600:
                return None
            session.last_access = monotonic()
            return session


def demo_call(question: str, previous: dict[str, JsonValue]) -> ToolCall | None:
    text = question.casefold()
    code = re.search(r"\b[sс][ -]?(\d{3})\b", text)
    day = re.search(r"\b\d{4}-\d{2}-\d{2}\b", text)
    if not any(term in text for term in (
        "план", "выпуск", "смен", "простой", "верну", "брак", "полчаса", "минут", "ночн", "дневн",
    )):
        return None
    scope = {key: previous[key] for key in ("machine_code", "shift_date", "shift_type") if key in previous}
    if code:
        scope["machine_code"] = "S-" + code[1]
    if day:
        scope["shift_date"] = day[0]
    if "ночн" in text:
        scope["shift_type"] = "night"
    elif "дневн" in text:
        scope["shift_type"] = "day"
    shifts = re.search(r"последн\w*\s+(\d+|пять)\s+смен", text)
    if shifts:
        args = {key: scope[key] for key in ("machine_code", "shift_type") if key in scope}
        args.update(last_n_shifts=5 if shifts[1] == "пять" else int(shifts[1]), group_by=["shift", "machine"])
        return ToolCall(name="get_production_metrics", arguments=args)
    minutes = re.search(r"(\d+(?:[.,]\d+)?)\s*мин", text)
    if minutes or any(word in text for word in ("полчаса", "вернуть час", "что изменится", "что если", "что, если")):
        scope["recovery_minutes"] = (
            float(minutes[1].replace(",", ".")) if minutes else (30 if "полчаса" in text else 60)
        )
        return ToolCall(name="investigate_and_simulate", arguments=scope)
    return ToolCall(name="investigate_shift", arguments=scope)


def supported_investigation(question: str, previous: dict[str, JsonValue]) -> tuple[ToolCall, Intent] | None:
    call = demo_call(question, previous)
    if call is None:
        return None
    text = question.casefold()
    if call.name == "investigate_and_simulate" and any(term in text for term in ("минут", "час")):
        return call, Intent(mode="what_if")
    if call.name == "investigate_shift" and "почему" in text and "machine_code" in call.arguments:
        return call, Intent(mode="diagnose")
    return None
