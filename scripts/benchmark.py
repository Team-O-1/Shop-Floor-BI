from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from logging import getLogger
from math import ceil, isclose
import os
from pathlib import Path
import platform
import re
from statistics import median
import sys
from time import perf_counter
from unittest.mock import patch
from urllib.parse import quote

import httpx
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.api import create_app
from backend.api.schemas import QueryResponse
from backend.llm.contracts import ProviderReply, ProviderRequest
from backend.llm.errors import LLMError, TransportError
from backend.llm.factory import build_provider
from backend.llm.ports import LLMProvider
from backend.llm.settings import LLMSettings
from backend.rag import KnowledgeBaseService, RagFilters
from backend.runtime import ROOT
from backend.tools.ports import StoredResultTable

from .benchmark_cases import RETRIEVAL_CASES, SCENARIOS, SUITE_VERSION, Turn, Value

MISSING = object()
TOP_K = 5
LOGGER = getLogger(__name__)


@dataclass
class Usage:
    attempts: int = 0
    replies: int = 0
    decision_attempts: int = 0
    decision_replies: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    replies_with_usage: int = 0
    errors: Counter = field(default_factory=Counter)
    models: set[str] = field(default_factory=set)

    def to_dict(self) -> dict:
        return {
            "attempts": self.attempts, "replies": self.replies, "errors": dict(self.errors),
            "decision_attempts": self.decision_attempts, "decision_replies": self.decision_replies,
            "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
            "replies_with_usage": self.replies_with_usage, "models": sorted(self.models),
        }


class MeasuredProvider:
    def __init__(self, provider: LLMProvider | None):
        self.provider = provider
        self.usage = Usage()

    def complete(self, request: ProviderRequest) -> ProviderReply:
        selection = bool(request.tools or "action" in (request.output_schema or {}).get("properties", {}))
        self.usage.attempts += 1
        self.usage.decision_attempts += selection
        try:
            if self.provider is None:
                raise TransportError("Benchmark provider outage")
            reply = self.provider.complete(request)
        except LLMError as error:
            self.usage.errors[type(error).__name__] += 1
            raise
        except httpx.RequestError:
            self.usage.errors["TransportError"] += 1
            raise
        self.usage.replies += 1
        self.usage.decision_replies += selection
        if reply.model:
            self.usage.models.add(reply.model)
        input_tokens = reply.usage.get("prompt_tokens", reply.usage.get("prompt_eval_count"))
        output_tokens = reply.usage.get("completion_tokens", reply.usage.get("eval_count"))
        if type(input_tokens) is int and type(output_tokens) is int:
            self.usage.replies_with_usage += 1
            self.usage.input_tokens += input_tokens
            self.usage.output_tokens += output_tokens
        return reply

    def close(self) -> None:
        if self.provider is not None:
            self.provider.close()


@dataclass(frozen=True)
class Check:
    kind: str
    name: str
    expected: object
    actual: object
    passed: bool


def same_value(actual, expected) -> bool:
    if actual is MISSING:
        return False
    if type(actual) in (float, int) and type(expected) in (float, int):
        return isclose(actual, expected, rel_tol=0, abs_tol=0.005)
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(same_value(a, b) for a, b in zip(actual, expected))
    return type(actual) is type(expected) and actual == expected


def lookup(value, path: str):
    for key in path.split("."):
        if isinstance(value, dict):
            value = value.get(key, MISSING)
        elif isinstance(value, list) and key.isdecimal() and int(key) < len(value):
            value = value[int(key)]
        else:
            return MISSING
    return value


def table_value(table: dict, reference: Value):
    rows = table["rows"]
    if reference.selector:
        key, expected = reference.selector
        matching = [row for row in rows if same_value(row.get(key, MISSING), expected)]
        return lookup(matching[0], reference.path) if len(matching) == 1 else MISSING
    if reference.path == "rows.count":
        return len(rows)
    if reference.path.startswith(("rows.sum.", "rows.each.", "rows.unique.")):
        _, operation, column = reference.path.split(".", 2)
        values = [row.get(column, MISSING) for row in rows]
        if not values or MISSING in values:
            return MISSING
        if operation == "sum":
            return sum(values) if all(type(value) in (int, float) for value in values) else MISSING
        if operation == "unique":
            return sorted(set(values)) if all(isinstance(value, str) for value in values) else MISSING
        return values
    return lookup(table, reference.path)


def scalar_check(kind: str, name: str, expected, actual) -> Check:
    return Check(kind, name, expected, "<missing>" if actual is MISSING else actual, same_value(actual, expected))


def normalize_answer(text: str) -> str:
    text = " ".join(text.casefold().replace("ё", "е").replace("−", "-").split())
    text = re.sub(r"(?<=\d) (?=\d{3}(?!\d))", "", text)
    return re.sub(r"(?<=\d),(?=\d)", ".", text)


def score_turn(spec: Turn, report: QueryResponse | None, tables: list[dict]) -> list[Check]:
    status = report.status if report else MISSING
    checks = [scalar_check("status", "status", spec.status, status)]
    if spec.no_tables:
        count = len(report.table_ids) if report else MISSING
        checks.append(scalar_check("uncertainty", "returned tables", 0, count))
    for ref in spec.values:
        table = next((item for item in reversed(tables) if item["source_tool"] == ref.tool), None)
        actual = table_value(table, ref) if table else MISSING
        name = f"{ref.tool}.{ref.path}" + (f" [{ref.selector[0]}={ref.selector[1]}]" if ref.selector else "")
        checks.append(scalar_check("value", name, ref.expected, actual))
    trace = {step.tool for step in report.trace if step.status in ("ok", "incomplete")} if report else set()
    for tool in spec.tools:
        checks.append(scalar_check("tool", tool, True, tool in trace))
    answer = normalize_answer(report.text) if report else ""
    for pattern in spec.answer:
        match = re.search(pattern, answer)
        checks.append(Check("text", "answer contains pattern", pattern, match.group() if match else None, bool(match)))
    return checks


def query_turn(client: TestClient, headers: dict, spec: Turn, provider: MeasuredProvider | None) -> dict:
    if provider:
        provider.usage = Usage()
    start = perf_counter()
    response = client.post("/api/query", headers=headers, json={"question": spec.question})
    latency_ms = (perf_counter() - start) * 1000
    report = QueryResponse.model_validate(response.json()) if response.is_success else None
    tables = []
    sources = {}
    if report:
        for table_id in dict.fromkeys(report.table_ids):
            payload = client.get(f"/api/tables/{quote(table_id, safe='')}", headers=headers)
            if payload.is_success:
                tables.append(StoredResultTable.model_validate(payload.json()).model_dump(mode="json"))
        opened_tables = {table["result_id"] for table in tables}
        refs = set(report.source_ids).union(*(fact.source_ids for fact in report.facts))
        for ref in sorted(refs):
            if ref in opened_tables:
                sources[ref] = True
                continue
            suffix = quote(ref, safe="")
            sources[ref] = any(client.get(f"/api/{endpoint}/{suffix}", headers=headers).is_success
                               for endpoint in ("sources", "tables"))
    checks = score_turn(spec, report, tables)
    return {
        "question": spec.question, "passed": all(check.passed for check in checks),
        "http_status": response.status_code, "status": report.status if report else None,
        "latency_ms": round(latency_ms, 3), "answer": report.text if report else None,
        "engine": report.engine if report else None, "answer_source": report.answer_source if report else None,
        "notes": list(report.notes) if report else [], "trace_steps": len(report.trace) if report else 0,
        "tables_opened": len(tables), "tables_returned": len(set(report.table_ids)) if report else 0,
        "sources": sources, "has_value_checks": bool(spec.values),
        "checks": [asdict(check) for check in checks], "provider": provider.usage.to_dict() if provider else None,
    }


def rate(passed: int, total: int) -> dict:
    return {"passed": passed, "total": total, "rate": passed / total if total else None}


def latency(samples: list[float]) -> dict:
    ordered = sorted(samples)
    if not ordered:
        return {"n": 0, "p50_ms": None, "p95_ms": None}
    return {"n": len(ordered), "p50_ms": round(median(ordered), 3),
            "p95_ms": ordered[ceil(0.95 * len(ordered)) - 1]}


def summarize_chat(runs: list[dict]) -> dict:
    turns = [turn for run in runs for turn in run["turns"]]
    followups = [turn for run in runs for turn in run["turns"][1:]]
    check_totals = Counter(check["kind"] for turn in turns for check in turn["checks"])
    passed_checks = Counter(check["kind"] for turn in turns for check in turn["checks"] if check["passed"])
    value_turns = [turn for turn in turns if turn["has_value_checks"]]
    model_turns = [turn for turn in turns if turn["provider"] and turn["provider"]["replies"]]
    decision_turns = [turn for turn in model_turns if turn["provider"]["decision_replies"]]
    provider_turns = [turn for turn in turns if turn["provider"] and turn["provider"]["attempts"]]
    usages = [turn["provider"] for turn in provider_turns]
    usage_keys = ("attempts", "replies", "decision_attempts", "decision_replies", "input_tokens", "output_tokens",
                  "replies_with_usage")
    errors = Counter()
    for usage in usages:
        errors.update(usage["errors"])
    groups = sorted({run["group"] for run in runs})
    return {
        "scenarios": rate(sum(all(t["passed"] for t in run["turns"]) for run in runs), len(runs)),
        "turns": rate(sum(t["passed"] for t in turns), len(turns)),
        "followups": rate(sum(t["passed"] for t in followups), len(followups)),
        "checks": {kind: rate(passed_checks[kind], total) for kind, total in sorted(check_totals.items())},
        "by_group": {group: rate(sum(t["passed"] for t in turns if t["group"] == group),
                                 sum(t["group"] == group for t in turns)) for group in groups},
        "latency": latency([t["latency_ms"] for t in turns]),
        "model_turn_latency": latency([t["latency_ms"] for t in model_turns]),
        "http_success": rate(sum(200 <= t["http_status"] < 300 for t in turns), len(turns)),
        "tables_opened": rate(sum(t["tables_opened"] for t in turns), sum(t["tables_returned"] for t in turns)),
        "table_evidence": rate(sum(t["tables_opened"] > 0 for t in value_turns), len(value_turns)),
        "api_source_refs_opened": rate(sum(sum(t["sources"].values()) for t in turns),
                                       sum(len(t["sources"]) for t in turns)),
        "answer_sources": dict(Counter(t["answer_source"] or "unmarked" for t in turns)),
        "model_answers": rate(sum(t["answer_source"] == "model" for t in turns), len(turns)),
        "provider_reached": rate(len(model_turns), len(turns)),
        "turns_with_provider_attempt": rate(sum(t["passed"] for t in provider_turns), len(provider_turns)),
        "turns_with_model_decision": rate(sum(t["passed"] for t in decision_turns), len(decision_turns)),
        "provider": {**{key: sum(usage[key] for usage in usages) for key in usage_keys}, "errors": dict(errors),
                     "models": sorted({model for usage in usages for model in usage["models"]})},
    }


def run_chat(args, settings: LLMSettings | None, scenarios: tuple) -> dict:
    runs = []
    for repetition in range(1, args.repeat + 1):
        base = build_provider(settings, LOGGER) if args.profile == "agent" else None
        provider = MeasuredProvider(base) if settings else None
        with patch.dict(os.environ, {"LLM_PROVIDER": "demo"}), TestClient(
            create_app(settings=settings, provider=provider, watch_interval=0), raise_server_exceptions=False,
        ) as client:
            health = client.get("/health").raise_for_status().json()
            for scenario in scenarios:
                session = client.post("/api/sessions", json={"dataset": scenario.dataset}).raise_for_status().json()
                headers = {"X-Session-Token": session["session_token"]}
                turns = []
                for spec in scenario.turns:
                    result = query_turn(client, headers, spec, provider)
                    turns.append({**result, "group": scenario.group})
                runs.append({"id": scenario.id, "group": scenario.group, "dataset": scenario.dataset,
                             "repetition": repetition, "turns": turns})
                if args.progress:
                    print(f"[{repetition}/{args.repeat}] {scenario.id}: "
                          f"{sum(t['passed'] for t in turns)}/{len(turns)}", file=sys.stderr, flush=True)
    return {"health": health, "summary": summarize_chat(runs), "runs": runs}


def run_retrieval() -> dict:
    kb = KnowledgeBaseService.from_directory(ROOT / "data" / "knowledge_base")
    results = []
    for case in RETRIEVAL_CASES:
        filters = RagFilters(doc_type=case.doc_type) if case.doc_type else None
        start = perf_counter()
        found = kb.search_docs(case.query, top_k=TOP_K, filters=filters, scope_ids=case.scope)
        elapsed = (perf_counter() - start) * 1000
        docs = [chunk.doc_id for chunk in found.chunks]
        relevant = set(case.relevant)
        rank = next((idx for idx, doc in enumerate(docs, 1) if doc in relevant), None)
        outside_scope = sorted(set(docs).intersection(case.forbidden))
        results.append({**asdict(case), "returned_docs": docs, "first_relevant_rank": rank,
                        "recall": len(relevant.intersection(docs)) / len(relevant) if relevant else None,
                        "latency_ms": round(elapsed, 3), "outside_scope": outside_scope})
    positive = [result for result in results if result["relevant"]]
    negative = [result for result in results if not result["relevant"]]
    scoped = [result for result in results if result["forbidden"]]
    return {"documents": len({chunk.doc_id for chunk in kb.chunks}), "chunks": len(kb.chunks), "top_k": TOP_K,
            "summary": {
                "hit_at_1": rate(sum(r["first_relevant_rank"] == 1 for r in positive), len(positive)),
                "hit_at_5": rate(sum(r["first_relevant_rank"] is not None for r in positive), len(positive)),
                "recall_at_5": sum(r["recall"] for r in positive) / len(positive),
                "mrr_at_5": sum(1 / r["first_relevant_rank"] for r in positive if r["first_relevant_rank"])
                / len(positive),
                "out_of_domain_false_positives": rate(sum(bool(r["returned_docs"]) for r in negative), len(negative)),
                "scope_violations": rate(sum(bool(r["outside_scope"]) for r in scoped), len(scoped)),
                "latency": latency([r["latency_ms"] for r in results]),
            }, "cases": results}


def profile_settings(args) -> LLMSettings | None:
    if args.profile == "demo":
        return None
    if args.profile == "outage":
        return LLMSettings.from_env({"LLM_AGENT_FIRST": "true"})
    config = ({key: value for key, value in dotenv_values(args.env_file).items() if value is not None}
              if args.env_file else {})
    config.update(os.environ)
    if args.agent_first is not None:
        config["LLM_AGENT_FIRST"] = str(args.agent_first).lower()
    return LLMSettings.from_env(config)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Shop Floor BI chat and RAG benchmarks.")
    parser.add_argument("--profile", choices=("demo", "agent", "outage"), default="demo")
    parser.add_argument("--suite", choices=("all", "chat", "rag"), default="all")
    parser.add_argument("--agent-first", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--env-file", type=Path, help="optional provider config for the live agent profile")
    parser.add_argument("--scenario", action="append", choices=[case.id for case in SCENARIOS])
    parser.add_argument("--repeat", type=int, default=1, help="repeat the chat suite with fresh sessions")
    parser.add_argument("--output", type=Path, help="write full JSON results to this path")
    parser.add_argument("--progress", action="store_true", help="print progress after each chat scenario")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    if args.suite == "rag" and (args.scenario or args.repeat != 1):
        parser.error("--scenario and --repeat apply to the chat suite")
    if args.env_file and not args.env_file.is_file():
        parser.error(f"file not found: {args.env_file}")
    if (args.env_file or args.agent_first is not None) and (args.profile != "agent" or args.suite == "rag"):
        parser.error("--env-file and --agent-first require the agent chat profile")
    try:
        settings = profile_settings(args) if args.suite != "rag" else None
    except ValidationError:
        parser.error("invalid LLM settings; verify the provider, model, credentials and limits")
    profile = {"name": args.profile}
    if settings:
        profile.update(provider=settings.provider, agent_first=settings.agent_first, tool_mode=settings.tool_mode,
                       request_timeout_seconds=settings.request_timeout, limits=settings.limits.model_dump())
        if args.profile == "agent":
            profile["model"] = settings.gigachat.model if settings.gigachat else settings.ollama.model
            if settings.ollama:
                profile.update(thinking=settings.ollama.think, max_output_tokens=settings.ollama.max_output_tokens)
    result = {"suite_version": SUITE_VERSION, "timestamp_utc": datetime.now(timezone.utc).isoformat(),
              "python": platform.python_version(), "platform": platform.platform(), "profile": profile}
    if args.suite in ("all", "chat"):
        scenarios = tuple(case for case in SCENARIOS if not args.scenario or case.id in args.scenario)
        result["chat"] = run_chat(args, settings, scenarios)
    if args.suite in ("all", "rag"):
        result["rag"] = run_retrieval()
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({key: value.get("summary", value) if isinstance(value, dict) else value
                      for key, value in result.items()}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
