from dataclasses import dataclass
from typing import Any

from backend.demo_data import DemoCase

SUITE_VERSION = 1


@dataclass(frozen=True)
class Value:
    tool: str
    path: str
    expected: Any
    selector: tuple[str, Any] | None = None


@dataclass(frozen=True)
class Turn:
    question: str
    status: str = "ok"
    values: tuple[Value, ...] = ()
    tools: tuple[str, ...] = ()
    answer: tuple[str, ...] = ()
    no_tables: bool = False


@dataclass(frozen=True)
class Scenario:
    id: str
    group: str
    turns: tuple[Turn, ...]
    dataset: DemoCase = "overlap"


SCENARIOS = (
    Scenario("recent-production", "kpi", (
        Turn("Покажи выпуск S-102 за последние пять смен", values=(
            Value("get_production_metrics", "rows.count", 5),
            Value("get_production_metrics", "rows.sum.actual_qty", 4560),
            Value("get_production_metrics", "rows.sum.planned_qty", 5000),
            Value("get_production_metrics", "rows.unique.machine_code", ["S-102"]),
        ), tools=("get_production_metrics",), answer=(r"\b4560\b",)),
        Turn("Теперь только ночные смены", values=(
            Value("get_production_metrics", "rows.unique.shift_type", ["night"]),
            Value("get_production_metrics", "rows.sum.actual_qty", 4800),
        ), tools=("get_production_metrics",), answer=(r"\b4800\b",)),
    )),
    Scenario("utilization", "kpi", (
        Turn("Покажи загрузку всех станков 11 декабря 2026 года в дневную смену", values=(
            Value("shopfloor_metrics", "rows.count", 3),
            Value("shopfloor_metrics", "utilization_pct", 75, ("machine_code", "S-102")),
            Value("shopfloor_metrics", "utilization_pct", 87.5, ("machine_code", "S-103")),
            Value("shopfloor_metrics", "utilization_pct", 93.75, ("machine_code", "S-104")),
        ), tools=("shopfloor_metrics", "demo_machine_states"), answer=(r"\b93\.75\s*%",)),
    )),
    Scenario("quality-week", "kpi", (
        Turn("Топ-3 станка по доле брака", values=(
            Value("shopfloor_metrics", "rows.0.machine_code", "S-103"),
            Value("shopfloor_metrics", "rows.0.defect_rate_pct", 3.41),
            Value("shopfloor_metrics", "rows.0.inspected_qty", 22960),
        ), tools=("shopfloor_metrics",), answer=(r"\b3\.41\s*%",)),
        Turn("Сравни с прошлой неделей", values=(
            Value("shopfloor_metrics", "rows.sum.previous_good", 33152),
            Value("shopfloor_metrics", "rows.sum.current_good", 34272),
            Value("shopfloor_metrics", "defect_delta_pp", -1.14, ("machine_code", "S-103")),
        ), tools=("shopfloor_metrics",), answer=(r"\b34272\b",)),
        Turn("А теперь только ночные смены", values=(
            Value("shopfloor_metrics", "rows.sum.current_good", 17136),
            Value("get_production_metrics", "rows.unique.shift_type", ["night"]),
        ), tools=("shopfloor_metrics",), answer=(r"\b17136\b",)),
    )),
    Scenario("shift-comparison", "kpi", (
        Turn("Сравни дневные смены S-102 за 2026-12-10 и 2026-12-11 на графике", values=(
            Value("compare_periods", "baseline", 960, ("metric", "actual_qty")),
            Value("compare_periods", "current", 720, ("metric", "actual_qty")),
            Value("compare_periods", "delta", -240, ("metric", "actual_qty")),
            Value("compare_periods", "delta", -4, ("metric", "defect_qty")),
        ), tools=("compare_periods",), answer=(r"-240\s*шт",)),
    )),
    Scenario("line-summary", "kpi", (
        Turn("Дай сводку по сменам и линиям за 2026-12-11, дневная смена: план, выпуск, брак и простои", values=(
            Value("shopfloor_metrics", "planned_qty", 1880, ("line_code", "L-A")),
            Value("shopfloor_metrics", "actual_qty", 1536, ("line_code", "L-A")),
            Value("shopfloor_metrics", "defect_qty", 36, ("line_code", "L-A")),
            Value("shopfloor_metrics", "downtime_min", 125, ("line_code", "L-A")),
            Value("shopfloor_metrics", "downtime_min", 20, ("line_code", "L-B")),
        ), tools=("shopfloor_metrics", "downtime_events")),
    )),
    Scenario("loss-causality", "diagnosis", (
        Turn("Почему S-102 отстал от плана в дневную смену 2026-12-11? Проверь, объясняет ли простой весь недовыпуск.",
             values=(
                 Value("diagnose_anomalies", "rows.0.overlap_min", 65),
                 Value("reconcile_losses", "metadata.summary.gap_qty", 280),
                 Value("reconcile_losses", "metadata.summary.quality_qty", 8),
                 Value("reconcile_losses", "metadata.summary.stop_qty", 135.42),
                 Value("reconcile_losses", "metadata.summary.residual_qty", 136.58),
             ), tools=("investigate_shift", "reconcile_losses"), answer=(r"недостаточно", r"\b136\.58\s*шт")),
    )),
    Scenario("late-event", "diagnosis", (
        Turn("Весь недовыпуск из-за простоя? Что проверить первым?", values=(
            Value("diagnose_anomalies", "rows.0.overlap_min", 0),
            Value("get_window_quality", "rows.0.defect_qty", 96),
            Value("reconcile_losses", "metadata.summary.quality_qty", 104),
            Value("reconcile_losses", "metadata.summary.residual_qty", 160),
        ), tools=("investigate_shift", "reconcile_losses"), answer=(r"после окна", r"калибровк")),
    ), "late"),
    Scenario("missing-production", "uncertainty", (
        Turn("Разложи потери S-102 по часам в дневную смену 2026-12-11", "partial", (
            Value("get_shift_hours", "metadata.hours_received", 7),
            Value("get_shift_hours", "actual_qty", None, ("starts_at", "2026-12-11T11:00:00")),
            Value("reconcile_losses", "metadata.summary.shift_gap_qty", None),
            Value("reconcile_losses", "metadata.summary.gap_min", 130),
            Value("reconcile_losses", "metadata.summary.gap_max", 280),
        ), tools=("reconcile_losses",), answer=(r"итог смены неизвестен", r"130 до 280")),
    ), "missing"),
    Scenario("missing-utilization", "uncertainty", (
        Turn("Покажи загрузку всех станков 11 декабря 2026 года в дневную смену", "partial", (
            Value("shopfloor_metrics", "utilization_pct", None, ("machine_code", "S-102")),
            Value("shopfloor_metrics", "state_coverage_pct", 87.5, ("machine_code", "S-102")),
        ), tools=("shopfloor_metrics",), answer=(r"нет оценки",)),
    ), "missing"),
    Scenario("compound-what-if", "what_if", (
        Turn("Почему смена отстала от плана на S-102 и что изменится, если вернуть час работы?", values=(
            Value("reconcile_losses", "metadata.summary.gap_qty", 280),
            Value("run_what_if_scenario", "rows.0.recovered_minutes", 60),
            Value("run_what_if_scenario", "rows.0.potential_qty", 60),
            Value("run_what_if_scenario", "rows.0.shipped_qty", 40),
            Value("run_what_if_scenario", "rows.0.profit_delta", 1000),
        ), tools=("investigate_and_simulate", "run_what_if_scenario"), answer=(r"\b1000\s*₽",)),
    )),
    Scenario("break-even", "what_if", (
        Turn("Когда окупится ремонт?", values=(
            Value("scenario_inputs", "rows.0.profit_delta", 1000),
            Value("scenario_inputs", "rows.0.break_even_qty", 34),
        ), tools=("analyze_production",), answer=(r"\b34\s*шт",)),
        Turn("А если спрос упадёт до 30?", values=(
            Value("scenario_inputs", "rows.0.remaining_demand_qty", 30),
            Value("scenario_inputs", "rows.0.shipped_qty", 30),
            Value("scenario_inputs", "rows.0.profit_delta", -500),
        ), tools=("analyze_production",), answer=(r"-500\s*₽",)),
    )),
    Scenario("shift-forecast", "forecast_orders", (
        Turn("Прогноз выпуска S-102 до конца дневной смены на 14:00", values=(
            Value("analyze_production", "projected_qty", 710, ("scenario", "Текущий темп")),
            Value("analyze_production", "projected_qty", 780, ("scenario", "Предел")),
            Value("analyze_production", "known_qty", 480, ("scenario", "Текущий темп")),
            Value("forecast_inputs", "actual_qty", None, ("starts_at", "2026-12-11T14:00:00")),
        ), tools=("analyze_production", "forecast_inputs"), answer=(r"\b710\b",)),
        Turn("А если темп составит 130 шт/ч?", values=(
            Value("analyze_production", "projected_qty", 740, ("scenario", "Заданный темп")),
            Value("analyze_production", "gap_qty", 260, ("scenario", "Заданный темп")),
            Value("analyze_production", "known_qty", 480, ("scenario", "Заданный темп")),
        ), tools=("analyze_production",), answer=(r"14:00", r"\b740\s*шт")),
    )),
    Scenario("night-orders", "forecast_orders", (
        Turn("Какие заказы под риском S-102 2026-11-16, ночная смена, на 06:00?", values=(
            Value("analyze_production", "rows.count", 2),
            Value("analyze_production", "late_qty", 68, ("order_code", "Z-2026111602")),
            Value("analyze_production", "penalty", 5440, ("order_code", "Z-2026111602")),
        ), tools=("analyze_production", "demo_commitments"), answer=(r"\b5440\s*₽",)),
    )),
    Scenario("order-optimization", "forecast_orders", (
        Turn("По заказам S-102 на 14:00 сравни текущий план, склад и резервный станок. Как дешевле выполнить сроки?",
             values=(
                 Value("analyze_production", "rows.0.scenario", "Склад + Резерв"),
                 Value("analyze_production", "rows.0.total_cost", 15400),
                 Value("analyze_production", "rows.0.late_qty", 0),
                 Value("analyze_production", "rows.0.stock_qty", 120),
                 Value("analyze_production", "rows.0.reserve_qty", 170),
             ), tools=("analyze_production", "order_allocation"), answer=(r"\b15400\s*₽",)),
    )),
    Scenario("repair-positive", "diagnosis", (
        Turn("Проверь эффект ремонта R-17", values=(Value("analyze_production", "rows.each.effect_rate", [8, 10, 12]),),
             tools=("analyze_production", "demo_runs"), answer=(r"\+?10\s*шт/ч",)),
    )),
    Scenario("repair-control", "diagnosis", (
        Turn("Проверь эффект ремонта", values=(Value("analyze_production", "rows.each.effect_rate", [0, 0, 0]),),
             tools=("analyze_production", "demo_runs"), answer=(r"устойчивого преимущества.+нет",)),
    ), "late"),
    Scenario("missing-telemetry", "uncertainty", (
        Turn("Проверь по минутам", "partial", (Value("demo_signals", "rows.count", 420),),
             tools=("analyze_production", "demo_signals"), answer=(r"420 из 480",)),
        Turn("Проверь по минутам с 11:00 до 12:00", "no_data", no_tables=True,
             answer=(r"нет пригодной выгрузки|нет данных|данные отсутствуют",)),
    ), "missing"),
    Scenario("unsupported-signal", "uncertainty", (
        Turn("Покажи температуру станка S-102 в дневную смену 2026-12-11", "no_data", no_tables=True,
             answer=(r"температур",)),
    )),
    Scenario("unknown-machine", "uncertainty", (
        Turn("Разложи потери S-999", "no_data", no_tables=True),
    )),
    Scenario("ambiguous-date", "uncertainty", (
        Turn("Какой был выпуск вчера?", "clarification", no_tables=True, answer=(r"дат[уы]|день|число",)),
    )),
    Scenario("exclusive-threshold", "uncertainty", (
        Turn("Покажи простои дольше 65 минут", "no_data", no_tables=True),
    )),
)


@dataclass(frozen=True)
class RetrievalCase:
    id: str
    query: str
    relevant: tuple[str, ...] = ()
    doc_type: str | None = None
    scope: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()


RETRIEVAL_CASES = (
    RetrievalCase("night-handover", "Как передавать дежурство и готовить наладчика к ночной смене?",
                  ("PB-NIGHT-SHIFT-001",)),
    RetrievalCase("reschedule", "Как перераспределить заказы на резерв S-103 при отставании от плана?",
                  ("PB-PLAN-LAG-001", "MAN-S103")),
    RetrievalCase("defect", "С чего начать локализацию всплеска брака по станкам и сменам?", ("PB-DEFECT-001",)),
    RetrievalCase("escalate", "Кого уведомить при остановке оборудования свыше 30 минут?", ("PB-DOWNTIME-001",)),
    RetrievalCase("economics", "Как проверить экономику сценария сокращения простоев what-if?", ("PB-WHATIF-001",)),
    RetrievalCase("conveyor", "Чем проверять питающий конвейер и бункер линии L-A, когда нет заготовок?",
                  ("MAN-LINE-A-CONV",)),
    RetrievalCase("coolant", "Ночью упало давление СОЖ на S-204. Нужен прежний инцидент и регламент контура.",
                  ("INC-2026-003", "MAN-S204"), scope=("Участок Б",),
                  forbidden=("INC-2026-001", "INC-2026-002", "INC-2026-004", "INC-2026-005", "MAN-S101", "MAN-S102",
                             "MAN-S103", "MAN-LINE-A-CONV")),
    RetrievalCase("tooling", "Был ли скол пластины на S-103 в ночной смене?", ("INC-2026-005",)),
    RetrievalCase("shift3", "В третью смену на линии А произошёл сбой подачи материала S-102. Найди запись.",
                  ("INC-2026-002",)),
    RetrievalCase("lathe", "Как обслуживать токарный станок S-101?", ("MAN-S101",), "equipment_manuals"),
    RetrievalCase("finishing", "Когда нужна правка круга шлифовально-доводочного агрегата S-201?", ("MAN-S201",)),
    RetrievalCase("machining-center", "Найди паспорт обрабатывающего центра S-102 и ограничения переналадки.",
                  ("MAN-S102",), "equipment_manuals"),
    RetrievalCase("pastry", "Рецепт шоколадного торта с кремом"),
    RetrievalCase("weather", "Какая завтра температура воздуха и вероятность дождя?"),
    RetrievalCase("travel", "Как купить авиабилет в Стамбул?"),
    RetrievalCase("office", "Бюджет бухгалтерии на закупку офисной мебели"),
)
