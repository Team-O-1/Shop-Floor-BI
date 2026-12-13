from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
import hashlib
import json
import logging
import re
from typing import Any, Literal, Protocol

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import Field, JsonValue, ValidationError as PydanticValidationError, field_validator
from referencing import Registry

from backend.llm.contracts import Fact, ToolCall, ToolContext, ToolResult, ToolSpec
from backend.tools.ports import DatabasePort, DatabaseQueryResult, ToolContract

logger = logging.getLogger(__name__)

DEFAULT_MAX_RESULT_CHARS = 8_000
RESERVED_CONTROL_NAMES: frozenset[str] = frozenset({"request_clarification", "finish_analysis"})
TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_SAFE_KEY_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,40}$")
_MACHINE_SCOPE_RE = re.compile(r"^S-\d+$", re.IGNORECASE)
_LINE_SCOPE_RE = re.compile(r"^L-[A-Za-z0-9]+$", re.IGNORECASE)
_WORKSHOP_SCOPE_RE = re.compile(r"^(?:участок\b|цех\b|ws-)", re.IGNORECASE)

ToolKind = Literal["query", "diagnosis", "scenario", "knowledge"]
ToolStatus = Literal["ok", "no_data", "incomplete", "forbidden", "failed"]

_TRUNCATION_NOTE = (
    "Результат сокращён по лимиту размера ответа; уточните фильтры или уменьшите выборку."
)


class ToolError(Exception):
    """Domain error carrying a safe, non-sensitive message for ToolResult.notes."""

    def __init__(self, safe_message: str, *, status: ToolStatus = "failed") -> None:
        super().__init__(safe_message)
        self.safe_message = safe_message.strip() or "Инструмент не смог подготовить результат."
        self.status: ToolStatus = status


class ToolValidationError(ToolError):
    """Raised when tool call arguments violate the declared JSON Schema."""

    def __init__(self, safe_message: str = "Аргументы вызова не соответствуют схеме инструмента.") -> None:
        super().__init__(safe_message, status="failed")


class ToolScopeError(ToolError):
    """Raised when requested entities are outside ToolContext.scope_ids."""

    def __init__(
        self,
        safe_message: str = "Запрошенные объекты выходят за пределы разрешённой области доступа.",
    ) -> None:
        super().__init__(safe_message, status="forbidden")


class ToolDependencyError(ToolError):
    """Raised when a required Block 2/3/5 dependency fails or is unavailable."""

    def __init__(self, safe_message: str = "Источник данных временно недоступен.") -> None:
        super().__init__(safe_message, status="failed")


class ToolRegistrationError(ValueError):
    """Raised when registering an invalid or conflicting tool in ToolRegistry."""


class ToolNotFoundError(ToolError, KeyError):
    """Raised when looking up an unregistered tool name in ToolRegistry."""

    def __init__(self, tool_name: str) -> None:
        super().__init__(f"Инструмент '{tool_name}' не зарегистрирован.", status="failed")
        self.tool_name = tool_name


def _find_forbidden_schema_ref(node: Any) -> str | None:
    if isinstance(node, Mapping):
        for ref_key in ("$ref", "$dynamicRef"):
            if ref_key in node:
                return ref_key
        for value in node.values():
            found = _find_forbidden_schema_ref(value)
            if found is not None:
                return found
    elif isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
        for item in node:
            found = _find_forbidden_schema_ref(item)
            if found is not None:
                return found
    return None


def validate_tool_spec(spec: ToolSpec) -> None:
    """Validate ToolSpec against Block 1 ToolCallingAgent invariants."""
    if not TOOL_NAME_RE.match(spec.name):
        raise ToolRegistrationError(f"Invalid tool name: {spec.name!r}")
    if spec.name in RESERVED_CONTROL_NAMES:
        raise ToolRegistrationError(f"Tool name conflicts with control action: {spec.name!r}")
    if not spec.description.strip():
        raise ToolRegistrationError(f"Tool '{spec.name}' must have a non-empty description")
    if not isinstance(spec.parameters, dict) or spec.parameters.get("type") != "object":
        raise ToolRegistrationError(f"Tool '{spec.name}' parameters must be a JSON object schema")

    forbidden_ref = _find_forbidden_schema_ref(spec.parameters)
    if forbidden_ref is not None:
        raise ToolRegistrationError(
            f"Tool '{spec.name}' schema must be inlined without {forbidden_ref}"
        )

    try:
        Draft202012Validator.check_schema(spec.parameters)
    except SchemaError as exc:
        raise ToolRegistrationError(f"Invalid JSON Schema for tool '{spec.name}': {exc.message}") from exc

    if spec.result_refs_field is not None:
        required = spec.parameters.get("required", ())
        properties = spec.parameters.get("properties", {})
        field = properties.get(spec.result_refs_field, {}) if isinstance(properties, Mapping) else {}
        items = field.get("items") if isinstance(field, Mapping) else None
        if (
            not isinstance(required, Sequence)
            or isinstance(required, (str, bytes))
            or spec.result_refs_field not in required
            or not isinstance(field, Mapping)
            or field.get("type") != "array"
            or not isinstance(items, Mapping)
            or items.get("type") != "string"
        ):
            raise ToolRegistrationError(
                f"Tool '{spec.name}' has invalid result_refs_field '{spec.result_refs_field}'"
            )
        min_items = field.get("minItems")
        if min_items is not None and (isinstance(min_items, bool) or not isinstance(min_items, int) or min_items < 1):
            raise ToolRegistrationError(
                f"Tool '{spec.name}' result_refs_field minItems must be an integer >= 1"
            )


def validate_tool_arguments(spec: ToolSpec, arguments: Mapping[str, Any]) -> dict[str, JsonValue]:
    """Validate call arguments against strict JSON constraints and spec.parameters."""
    if not isinstance(arguments, Mapping):
        raise ToolValidationError("Аргументы вызова должны быть JSON-объектом.")
    try:
        call = ToolCall(name=spec.name, arguments=dict(arguments))
    except (PydanticValidationError, TypeError, ValueError):
        raise ToolValidationError("Аргументы вызова содержат недопустимые JSON-значения.") from None

    validator = Draft202012Validator(spec.parameters, registry=Registry())
    errors = sorted(validator.iter_errors(call.arguments), key=lambda err: tuple(str(p) for p in err.path))
    if errors:
        first = errors[0]
        path = ".".join(str(part) for part in first.path)
        if path:
            raise ToolValidationError(f"Некорректное значение параметра '{path}'.")
        raise ToolValidationError("Аргументы вызова не соответствуют схеме инструмента.")
    return dict(call.arguments)


def canonical_json(value: Any) -> str:
    """Serialize a JSON-compatible object deterministically without NaN/Inf."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def make_result_id(
    tool_name: str,
    arguments: Mapping[str, Any],
    context: ToolContext,
    *,
    status: ToolStatus = "ok",
    discriminator: str = "",
) -> str:
    """Create a deterministic result_id scoped to run, context, args, and outcome status."""
    try:
        args_repr = canonical_json(dict(arguments))
    except (TypeError, ValueError):
        args_repr = repr(sorted((str(k), repr(v)) for k, v in arguments.items()))
    payload = canonical_json(
        {
            "tool": tool_name,
            "args": args_repr,
            "run_id": context.run_id,
            "principal_id": context.principal_id,
            "scope_ids": list(context.scope_ids),
            "status": status,
            "discriminator": discriminator,
        }
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    return f"{tool_name}_{digest}"


def make_fact_id(result_id: str, key: str) -> str:
    """Create a deterministic, collision-free fact_id scoped to a result_id."""
    cleaned = key.strip()
    if _SAFE_KEY_RE.match(cleaned):
        return f"{result_id}:{cleaned}"
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:10]
    return f"{result_id}:k_{digest}"


def build_safe_error_result(
    tool_name: str,
    arguments: Mapping[str, Any],
    context: ToolContext,
    *,
    kind: ToolKind = "query",
    safe_message: str,
    status: ToolStatus = "failed",
    period: str = "",
    discriminator: str = "",
    max_chars: int = DEFAULT_MAX_RESULT_CHARS,
) -> ToolResult:
    """Build a deterministic, size-bounded error ToolResult without leaking internals."""
    result_id = make_result_id(
        tool_name,
        arguments,
        context,
        status=status,
        discriminator=discriminator or safe_message,
    )
    result = ToolResult(
        result_id=result_id,
        status=status,
        kind=kind,
        facts=(),
        period=period,
        notes=(safe_message.strip() or "Инструмент не смог подготовить результат.",),
    )
    return fit_tool_result_to_limit(
        result,
        max_chars=max_chars,
        mark_incomplete_on_truncate=False,
    )


def _json_length(result: ToolResult) -> int:
    return len(result.model_dump_json())


def _truncate_str(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


def _shrink_fact(fact: Fact, *, max_label_chars: int, max_value_chars: int) -> Fact:
    updates: dict[str, Any] = {}
    if len(fact.label) > max_label_chars:
        updates["label"] = _truncate_str(fact.label, max_label_chars)
    if isinstance(fact.value, str) and len(fact.value) > max_value_chars:
        updates["value"] = _truncate_str(fact.value, max_value_chars)
    if not updates:
        return fact
    return fact.model_copy(update=updates)


def _max_fitting_prefix(
    base_result: ToolResult,
    facts: tuple[Fact, ...],
    *,
    max_chars: int,
) -> int:
    low = 0
    high = len(facts)
    best = 0
    while low <= high:
        mid = (low + high) // 2
        candidate = base_result.model_copy(update={"facts": facts[:mid]})
        if _json_length(candidate) <= max_chars:
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    return best


def _fit_notes_and_period(
    result: ToolResult,
    *,
    max_chars: int,
    truncation_note: str,
) -> ToolResult:
    notes = result.notes
    if truncation_note not in notes:
        notes = (*notes, truncation_note)
    candidate = result.model_copy(update={"notes": notes})
    if _json_length(candidate) <= max_chars:
        return candidate

    candidate = result.model_copy(update={"notes": (truncation_note,)})
    if _json_length(candidate) <= max_chars:
        return candidate

    candidate = result.model_copy(update={"notes": (_truncate_str(truncation_note, 64),), "period": ""})
    if _json_length(candidate) <= max_chars:
        return candidate

    return result.model_copy(update={"notes": (), "period": ""})


def fit_tool_result_to_limit(
    result: ToolResult,
    *,
    max_chars: int = DEFAULT_MAX_RESULT_CHARS,
    mark_incomplete_on_truncate: bool = True,
) -> ToolResult:
    """Bound serialized ToolResult JSON length strictly within max_chars."""
    if max_chars < 256:
        raise ValueError("max_chars must be at least 256")
    if _json_length(result) <= max_chars:
        return result

    facts = result.facts
    strings_trimmed = False
    base = _fit_notes_and_period(
        result.model_copy(update={"facts": ()}),
        max_chars=max_chars,
        truncation_note=_TRUNCATION_NOTE,
    )

    kept_count = _max_fitting_prefix(base, facts, max_chars=max_chars)
    if kept_count == 0 and facts:
        for limit_len in (max(64, max_chars // 3), max(64, max_chars // 6), 64):
            shrunk_first = _shrink_fact(facts[0], max_label_chars=120, max_value_chars=limit_len)
            test_facts = (shrunk_first, *facts[1:])
            kept_count = _max_fitting_prefix(base, test_facts, max_chars=max_chars)
            if kept_count > 0:
                facts = tuple(
                    _shrink_fact(item, max_label_chars=120, max_value_chars=limit_len)
                    for item in test_facts[:kept_count]
                )
                kept_count = _max_fitting_prefix(base, facts, max_chars=max_chars)
                strings_trimmed = True
                break

    kept_facts = facts[:kept_count]
    truncated = len(kept_facts) < len(result.facts) or strings_trimmed
    next_status = result.status
    if (
        truncated
        and result.status == "ok"
        and mark_incomplete_on_truncate
        and result.kind in {"query", "diagnosis"}
    ):
        next_status = "incomplete"

    bounded = base.model_copy(update={"status": next_status, "facts": kept_facts})
    if _json_length(bounded) <= max_chars:
        return bounded

    return bounded.model_copy(update={"facts": ()})


class ToolHandler(Protocol):
    """Unified tool interface consumed by ToolRegistry."""

    name: str

    def spec(self, context: ToolContext) -> ToolSpec:
        ...

    def execute(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        ...


class BaseTool(ABC):
    """Template base class providing validation, deterministic IDs, limits, and safe errors."""

    name: str
    description: str
    kind: ToolKind
    result_refs_field: str | None = None
    mark_incomplete_on_truncate: bool = True

    def __init__(self, *, max_result_chars: int = DEFAULT_MAX_RESULT_CHARS) -> None:
        if max_result_chars < 256:
            raise ValueError("max_result_chars must be at least 256")
        self._max_result_chars = max_result_chars

    @abstractmethod
    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        """Return a flat Draft 2020-12 JSON Schema for the tool arguments."""

    @abstractmethod
    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        """Execute domain logic using validated arguments and return a ToolResult."""

    def spec(self, context: ToolContext) -> ToolSpec:
        tool_spec = ToolSpec(
            name=self.name,
            description=self.description,
            parameters=self.parameters_schema(context),
            result_refs_field=self.result_refs_field,
        )
        validate_tool_spec(tool_spec)
        return tool_spec

    def execute(self, arguments: Mapping[str, JsonValue], context: ToolContext) -> ToolResult:
        """Validate arguments, execute safely, enforce size limits, and sanitize failures."""
        try:
            tool_spec = self.spec(context)
            validated_args = validate_tool_arguments(tool_spec, arguments)
            raw_result = self._run(validated_args, context)
            if not isinstance(raw_result, ToolResult):
                raise ToolDependencyError("Инструмент вернул некорректный формат результата.")
            if raw_result.kind != self.kind:
                raw_result = raw_result.model_copy(update={"kind": self.kind})
            return fit_tool_result_to_limit(
                raw_result,
                max_chars=self._max_result_chars,
                mark_incomplete_on_truncate=self.mark_incomplete_on_truncate,
            )
        except ToolError as err:
            return self.error_result(
                arguments,
                context,
                safe_message=err.safe_message,
                status=err.status,
                discriminator=type(err).__name__,
            )
        except Exception as exc:
            logger.warning("[Tools]: Ошибка инструмента %s (%s)", self.name, type(exc).__name__)
            return self.error_result(
                arguments,
                context,
                safe_message="Инструмент не смог подготовить результат.",
                status="failed",
                discriminator=type(exc).__name__,
            )

    def make_result_id(
        self,
        arguments: Mapping[str, Any],
        context: ToolContext,
        *,
        status: ToolStatus = "ok",
        discriminator: str = "",
    ) -> str:
        return make_result_id(
            self.name,
            arguments,
            context,
            status=status,
            discriminator=discriminator,
        )

    @staticmethod
    def make_fact_id(result_id: str, key: str) -> str:
        return make_fact_id(result_id, key)

    def build_result(
        self,
        arguments: Mapping[str, Any],
        context: ToolContext,
        *,
        status: ToolStatus = "ok",
        facts: Sequence[Fact] = (),
        period: str = "",
        notes: Sequence[str] = (),
        discriminator: str = "",
    ) -> ToolResult:
        result_id = self.make_result_id(
            arguments,
            context,
            status=status,
            discriminator=discriminator,
        )
        return ToolResult(
            result_id=result_id,
            status=status,
            kind=self.kind,
            facts=tuple(facts),
            period=period,
            notes=tuple(notes),
        )

    def error_result(
        self,
        arguments: Mapping[str, Any],
        context: ToolContext,
        *,
        safe_message: str,
        status: ToolStatus = "failed",
        period: str = "",
        discriminator: str = "",
    ) -> ToolResult:
        return build_safe_error_result(
            self.name,
            arguments,
            context,
            kind=self.kind,
            safe_message=safe_message,
            status=status,
            period=period,
            discriminator=discriminator,
            max_chars=self._max_result_chars,
        )


def _strip_optional(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


class ScopeHierarchyEntry(ToolContract):
    """Single machine -> line -> workshop link for hierarchical scope resolution."""

    machine_code: str | None = None
    line_code: str | None = None
    workshop_code: str | None = None
    workshop_name: str | None = None

    @field_validator("machine_code", "line_code", "workshop_code", "workshop_name", mode="before")
    @classmethod
    def _clean_fields(cls, value: Any) -> Any:
        return _strip_optional(value)


class ScopeRequest(ToolContract):
    """Requested shop-floor scope filters extracted from tool arguments."""

    workshop_name: str | None = None
    line_code: str | None = None
    machine_code: str | None = None
    shift_name: str | None = None
    shift_type: Literal["day", "night"] | None = None

    @field_validator("workshop_name", "line_code", "machine_code", "shift_name", "shift_type", mode="before")
    @classmethod
    def _clean_fields(cls, value: Any) -> Any:
        return _strip_optional(value)


class ResolvedScope(ToolContract):
    """Effective authorized DB filters produced by resolve_scope."""

    allowed: bool
    unrestricted: bool = False
    authorized_scope_ids: tuple[str, ...] = ()
    machine_codes: tuple[str, ...] = ()
    line_codes: tuple[str, ...] = ()
    workshop_names: tuple[str, ...] = ()
    shift_name: str | None = None
    shift_type: Literal["day", "night"] | None = None
    notes: tuple[str, ...] = ()


class DataCoverageReport(ToolContract):
    """Data completeness and status assessment produced by check_data_coverage."""

    status: Literal["ok", "incomplete", "no_data"]
    row_count: int = Field(ge=0)
    is_complete: bool
    is_mocked: bool = False
    truncated: bool = False
    missing_entities: tuple[str, ...] = ()
    missing_periods: tuple[str, ...] = ()
    null_metric_rows: int = Field(default=0, ge=0)
    notes: tuple[str, ...] = ()


def _dedupe_tokens(values: Iterable[str | None]) -> tuple[str, ...]:
    seen: dict[str, str] = {}
    for item in values:
        if item is None:
            continue
        cleaned = item.strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in seen:
            seen[key] = cleaned
    return tuple(seen.values())


def load_scope_hierarchy(db: DatabasePort) -> tuple[ScopeHierarchyEntry, ...]:
    """Load machine/line/workshop hierarchy from DatabasePort when tables are present."""
    snapshot = db.get_schema_snapshot()
    if "machines" not in snapshot.tables:
        return ()

    allowed_tables = [tbl for tbl in ("machines", "lines", "workshops") if tbl in snapshot.tables]
    if {"machines", "lines", "workshops"}.issubset(snapshot.tables):
        sql = (
            "SELECT m.machine_code, l.line_code, w.workshop_code, w.workshop_name "
            "FROM machines m "
            "LEFT JOIN lines l ON m.line_id = l.line_id "
            "LEFT JOIN workshops w ON m.workshop_id = w.workshop_id"
        )
    elif {"machines", "workshops"}.issubset(snapshot.tables):
        sql = (
            "SELECT m.machine_code, NULL AS line_code, w.workshop_code, w.workshop_name "
            "FROM machines m LEFT JOIN workshops w ON m.workshop_id = w.workshop_id"
        )
    else:
        sql = "SELECT machine_code, NULL AS line_code, NULL AS workshop_code, NULL AS workshop_name FROM machines"

    result = db.execute_query(sql, allowed_tables=allowed_tables)
    entries: list[ScopeHierarchyEntry] = []
    for row in result.rows:
        entry = ScopeHierarchyEntry(
            machine_code=str(row["machine_code"]) if row.get("machine_code") is not None else None,
            line_code=str(row["line_code"]) if row.get("line_code") is not None else None,
            workshop_code=str(row["workshop_code"]) if row.get("workshop_code") is not None else None,
            workshop_name=str(row["workshop_name"]) if row.get("workshop_name") is not None else None,
        )
        if any((entry.machine_code, entry.line_code, entry.workshop_code, entry.workshop_name)):
            entries.append(entry)
    return tuple(entries)


def _entry_matches_tokens(entry: ScopeHierarchyEntry, tokens_cf: set[str]) -> bool:
    candidates = (entry.machine_code, entry.line_code, entry.workshop_code, entry.workshop_name)
    return any(val is not None and val.casefold() in tokens_cf for val in candidates)


def _resolve_with_hierarchy(
    normalized_scopes: tuple[str, ...],
    req: ScopeRequest,
    hierarchy: Sequence[ScopeHierarchyEntry],
) -> ResolvedScope:
    scope_cf = {item.casefold() for item in normalized_scopes}
    authorized = [entry for entry in hierarchy if _entry_matches_tokens(entry, scope_cf)]
    if not authorized:
        return ResolvedScope(
            allowed=False,
            authorized_scope_ids=normalized_scopes,
            shift_name=req.shift_name,
            shift_type=req.shift_type,
            notes=("В области доступа не найдены разрешённые объекты оборудования.",),
        )

    filtered = list(authorized)
    if req.workshop_name is not None:
        ws_cf = req.workshop_name.casefold()
        filtered = [
            entry for entry in filtered
            if (entry.workshop_name and entry.workshop_name.casefold() == ws_cf)
            or (entry.workshop_code and entry.workshop_code.casefold() == ws_cf)
        ]
    if req.line_code is not None:
        line_cf = req.line_code.casefold()
        filtered = [
            entry for entry in filtered
            if entry.line_code and entry.line_code.casefold() == line_cf
        ]
    if req.machine_code is not None:
        mach_cf = req.machine_code.casefold()
        filtered = [
            entry for entry in filtered
            if entry.machine_code and entry.machine_code.casefold() == mach_cf
        ]

    if not filtered:
        return ResolvedScope(
            allowed=False,
            authorized_scope_ids=normalized_scopes,
            shift_name=req.shift_name,
            shift_type=req.shift_type,
            notes=("Запрошенные объекты выходят за пределы разрешённой области доступа.",),
        )

    return ResolvedScope(
        allowed=True,
        authorized_scope_ids=normalized_scopes,
        machine_codes=_dedupe_tokens(entry.machine_code for entry in filtered),
        line_codes=_dedupe_tokens(entry.line_code for entry in filtered),
        workshop_names=_dedupe_tokens(entry.workshop_name for entry in filtered),
        shift_name=req.shift_name,
        shift_type=req.shift_type,
    )


def _classify_scope_tokens(
    normalized_scopes: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    machines: list[str] = []
    lines: list[str] = []
    workshops: list[str] = []
    unknown: list[str] = []
    for token in normalized_scopes:
        if _MACHINE_SCOPE_RE.match(token):
            machines.append(token)
        elif _LINE_SCOPE_RE.match(token):
            lines.append(token)
        elif _WORKSHOP_SCOPE_RE.match(token):
            workshops.append(token)
        else:
            unknown.append(token)
    return tuple(machines), tuple(lines), tuple(workshops), tuple(unknown)


def _resolve_without_hierarchy(normalized_scopes: tuple[str, ...], req: ScopeRequest) -> ResolvedScope:
    scope_cf = {item.casefold() for item in normalized_scopes}
    scope_machines, scope_lines, scope_workshops, scope_unknown = _classify_scope_tokens(normalized_scopes)
    has_broader_than_machine = bool(scope_lines or scope_workshops or scope_unknown)
    has_broader_than_line = bool(scope_workshops or scope_unknown)

    if req.machine_code is not None and req.machine_code.casefold() not in scope_cf:
        if not has_broader_than_machine:
            return ResolvedScope(
                allowed=False,
                authorized_scope_ids=normalized_scopes,
                shift_name=req.shift_name,
                shift_type=req.shift_type,
                notes=("Нет доступа к запрошенному станку.",),
            )

    if req.line_code is not None and req.line_code.casefold() not in scope_cf:
        if not has_broader_than_line:
            return ResolvedScope(
                allowed=False,
                authorized_scope_ids=normalized_scopes,
                shift_name=req.shift_name,
                shift_type=req.shift_type,
                notes=("Нет доступа к запрошенной линии.",),
            )

    if req.workshop_name is not None and req.workshop_name.casefold() not in scope_cf:
        if scope_workshops and not scope_unknown and not scope_machines and not scope_lines:
            return ResolvedScope(
                allowed=False,
                authorized_scope_ids=normalized_scopes,
                shift_name=req.shift_name,
                shift_type=req.shift_type,
                notes=("Нет доступа к запрошенному участку.",),
            )

    machine_codes = (req.machine_code,) if req.machine_code else scope_machines
    line_codes = (req.line_code,) if req.line_code else scope_lines
    workshop_names = (req.workshop_name,) if req.workshop_name else scope_workshops

    return ResolvedScope(
        allowed=True,
        authorized_scope_ids=normalized_scopes,
        machine_codes=machine_codes,
        line_codes=line_codes,
        workshop_names=workshop_names,
        shift_name=req.shift_name,
        shift_type=req.shift_type,
    )


def resolve_scope(
    context: ToolContext,
    request: ScopeRequest | Mapping[str, Any] | None = None,
    *,
    hierarchy: Sequence[ScopeHierarchyEntry] | None = None,
    db: DatabasePort | None = None,
    fetch_hierarchy: bool = False,
) -> ResolvedScope:
    """Resolve effective authorized filters by intersecting request filters with ToolContext.scope_ids."""
    if request is None:
        req = ScopeRequest()
    elif isinstance(request, ScopeRequest):
        req = request
    else:
        req = ScopeRequest.model_validate(dict(request))

    normalized_scopes = _dedupe_tokens(context.scope_ids)
    if not normalized_scopes:
        return ResolvedScope(
            allowed=True,
            unrestricted=True,
            authorized_scope_ids=(),
            machine_codes=(req.machine_code,) if req.machine_code else (),
            line_codes=(req.line_code,) if req.line_code else (),
            workshop_names=(req.workshop_name,) if req.workshop_name else (),
            shift_name=req.shift_name,
            shift_type=req.shift_type,
        )

    resolved_hierarchy = tuple(hierarchy) if hierarchy is not None else ()
    if not resolved_hierarchy and fetch_hierarchy and db is not None:
        resolved_hierarchy = load_scope_hierarchy(db)

    if resolved_hierarchy:
        return _resolve_with_hierarchy(normalized_scopes, req, resolved_hierarchy)
    return _resolve_without_hierarchy(normalized_scopes, req)


def _find_missing_values(
    rows: Sequence[Mapping[str, JsonValue]],
    field: str | None,
    expected: Sequence[str],
) -> tuple[str, ...]:
    cleaned_expected = _dedupe_tokens(expected)
    if not cleaned_expected or not field:
        return ()
    present_cf = {
        str(row[field]).strip().casefold()
        for row in rows
        if row.get(field) not in (None, "")
    }
    return tuple(item for item in cleaned_expected if item.casefold() not in present_cf)


def check_data_coverage(
    query_result: DatabaseQueryResult,
    *,
    limit: int | None = None,
    entity_field: str | None = None,
    expected_entities: Sequence[str] = (),
    period_field: str | None = None,
    expected_periods: Sequence[str] = (),
    required_fields: Sequence[str] = (),
) -> DataCoverageReport:
    """Assess completeness of a database query result for status and diagnostic notes."""
    row_count = len(query_result.rows)
    if row_count == 0:
        return DataCoverageReport(
            status="no_data",
            row_count=0,
            is_complete=False,
            is_mocked=query_result.is_mocked,
            truncated=False,
            missing_entities=_dedupe_tokens(expected_entities),
            missing_periods=_dedupe_tokens(expected_periods),
            notes=("По заданным фильтрам и периоду данные в БД не найдены.",),
        )

    notes: list[str] = []
    truncated = query_result.truncated or (limit is not None and limit > 0 and row_count >= limit)
    if truncated:
        notes.append(f"Выборка ограничена лимитом ({row_count} строк); в БД могут быть дополнительные записи.")

    missing_entities = _find_missing_values(query_result.rows, entity_field, expected_entities)
    if missing_entities:
        notes.append(f"Отсутствуют данные по объектам: {', '.join(missing_entities)}.")

    missing_periods = _find_missing_values(query_result.rows, period_field, expected_periods)
    if missing_periods:
        notes.append(f"Отсутствуют данные за периоды: {', '.join(missing_periods)}.")

    null_metric_rows = 0
    if required_fields:
        null_metric_rows = sum(
            1
            for row in query_result.rows
            if any(row.get(field) is None for field in required_fields)
        )
        if null_metric_rows > 0:
            notes.append(f"В {null_metric_rows} строках отсутствуют значения обязательных показателей.")

    if query_result.is_mocked:
        notes.append("Данные получены из тестовой витрины (mock).")

    is_complete = not (truncated or missing_entities or missing_periods or null_metric_rows > 0)
    status: Literal["ok", "incomplete"] = "ok" if is_complete else "incomplete"
    return DataCoverageReport(
        status=status,
        row_count=row_count,
        is_complete=is_complete,
        is_mocked=query_result.is_mocked,
        truncated=truncated,
        missing_entities=missing_entities,
        missing_periods=missing_periods,
        null_metric_rows=null_metric_rows,
        notes=tuple(notes),
    )
