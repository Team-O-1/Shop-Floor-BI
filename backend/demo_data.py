"""Versioned synthetic shop-floor cases. All stored timestamps are local Europe/Moscow time."""

from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
import sqlite3
from typing import Literal, get_args

from backend.rag.models import RagChunkMetadata, RagDocument
from backend.tools.sql.core_db_creation import create_core_tables
from backend.tools.sql.extended_db_creation import init_tables

DemoCase = Literal["overlap", "late", "missing"]
DEMO_CASES = get_args(DemoCase)
DEMO_DATE = date(2026, 12, 11)
DEMO_VERSION = 1
DEMO_TIMEZONE = "Europe/Moscow"
CASE_TITLES = {
    "overlap": "Простой совпал с недовыпуском",
    "late": "Простой начался после недовыпуска",
    "missing": "Нет данных за один час",
}
ASSUMPTIONS = {
    "good_units_per_hour": 60,
    "downstream_capacity_qty": 50,
    "remaining_demand_qty": 40,
    "margin_per_unit": 150,
    "implementation_cost": 5000,
}


def seed_demo(path: Path, case: DemoCase) -> RagDocument:
    event_start = f"{DEMO_DATE}T{'12' if case == 'late' else '10'}:15:00"
    event_end = f"{DEMO_DATE}T{'13' if case == 'late' else '11'}:20:00"
    document_id = f"demo_s102_inspection_{case}"
    inspection = (
        "После 12:15 техник обнаружил ослабление натяжения конвейера."
        if case == "late" else
        "Техник подтвердил блокировку подачи заготовок из-за ослабления натяжения конвейера."
    )

    with closing(sqlite3.connect(path)) as conn:
        create_core_tables(conn)
        init_tables(conn)
        with conn:
            conn.execute(
                "CREATE TABLE demo_hourly_plan (machine_id INTEGER REFERENCES machines(machine_id), "
                "shift_id INTEGER REFERENCES shifts(shift_id), starts_at TEXT, ends_at TEXT, planned_qty INTEGER, "
                "PRIMARY KEY (machine_id, starts_at))"
            )
            conn.execute(
                "CREATE TABLE demo_event_sources (event_id INTEGER PRIMARY KEY REFERENCES downtime_events(id), "
                "doc_id TEXT NOT NULL)"
            )
            conn.execute("INSERT INTO workshops VALUES (1, 'WS-1', 'Механический цех')")
            conn.execute("INSERT INTO lines VALUES (1, 'L-A', 1, 'Линия A')")
            conn.execute("INSERT INTO machines VALUES (1, 'S-102', 1, 1, 'cnc', 150)")
            conn.execute("CREATE UNIQUE INDEX production_hour ON production_metrics(machine_id, recorded_at)")
            for offset in range(5, -1, -1):
                day = DEMO_DATE - timedelta(days=offset)
                for shift_type, hour in (("night", 0), ("day", 8)):
                    start = datetime.combine(day, time(hour))
                    end = start + timedelta(hours=8)
                    label = f"{day} {'Ночь' if shift_type == 'night' else 'День'}"
                    shift = conn.execute(
                        "INSERT INTO shifts(shift_name, shift_type, start_time, end_time) VALUES (?, ?, ?, ?)",
                        (label, shift_type, start.isoformat(), end.isoformat()),
                    )
                    is_target = offset == 0 and shift_type == "day"
                    good = (125, 125, 0, 0, 112, 118, 120, 120) if is_target else (120,) * 8
                    for idx, output in enumerate(good):
                        timestamp = (start + timedelta(hours=idx)).isoformat()
                        hour_end = (start + timedelta(hours=idx + 1)).isoformat()
                        conn.execute(
                            "INSERT INTO demo_hourly_plan VALUES (1, ?, ?, ?, 125)",
                            (shift.lastrowid, timestamp, hour_end),
                        )
                        if is_target and case == "missing" and idx == 3:
                            continue
                        quality_spike = is_target and case == "late" and idx in (2, 3)
                        defects = 48 if quality_spike else (2 if output else 0)
                        conn.execute(
                            "INSERT INTO production_metrics "
                            "(recorded_at, shift_id, workshop_id, line_id, machine_id, planned_qty, actual_qty, "
                            "defect_qty, defect_reason, order_status) "
                            "VALUES (?, ?, 1, 1, 1, 125, ?, ?, ?, 'completed')",
                            (timestamp, shift.lastrowid, output, defects, "калибровка" if defects == 48 else None),
                        )
                    if is_target:
                        conn.execute(
                            "INSERT INTO downtime_events VALUES (1, 1, 1, ?, ?, ?, 65, 'Остановка подачи', ?)",
                            (shift.lastrowid, event_start, event_end, inspection),
                        )
                        conn.execute("INSERT INTO demo_event_sources VALUES (1, ?)", (document_id,))
                        conn.execute(
                            "INSERT INTO open_incidents VALUES ('DEMO-S102-1', ?, ?, ?, 1, 1, 1, 1, "
                            "'high', 'closed', 'equipment_failure', 'Остановка подачи S-102', ?, 'Смена')",
                            (event_start, event_end, shift.lastrowid, inspection),
                        )

    return RagDocument(
        doc_id=document_id,
        title="Текущая запись осмотра S-102",
        source="downtime_events:1",
        content=f"## Осмотр конвейера\n\nСобытие 1 на S-102, {event_start} — {event_end}. {inspection}",
        metadata=RagChunkMetadata(
            doc_type="incidents_log", machine_code="S-102", line_code="L-A", workshop_name="Механический цех",
            shift_name=f"{DEMO_DATE} День", timestamp=event_end,
        ),
    )
