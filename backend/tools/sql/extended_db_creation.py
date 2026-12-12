from __future__ import annotations

import sqlite3
from pathlib import Path

DDL_NEW_TABLES = """
CREATE TABLE IF NOT EXISTS unit_economics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workshop_id INTEGER REFERENCES workshops(workshop_id),
    line_id INTEGER REFERENCES lines(line_id),
    machine_id INTEGER REFERENCES machines(machine_id),
    product_code TEXT NOT NULL,
    unit_price REAL NOT NULL,
    variable_cost_per_unit REAL NOT NULL,
    margin_per_unit REAL NOT NULL,
    defect_cost_per_unit REAL NOT NULL,
    fixed_cost_per_shift REAL NOT NULL,
    downtime_cost_per_hour REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'RUB',
    effective_from TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capacity_and_demand (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workshop_id INTEGER REFERENCES workshops(workshop_id),
    line_id INTEGER REFERENCES lines(line_id),
    machine_id INTEGER REFERENCES machines(machine_id),
    shift_id INTEGER REFERENCES shifts(shift_id),
    product_code TEXT NOT NULL,
    line_max_capacity_per_hour REAL NOT NULL,
    shift_capacity_qty INTEGER NOT NULL,
    demand_qty INTEGER NOT NULL,
    committed_qty INTEGER NOT NULL,
    remaining_demand_qty INTEGER NOT NULL,
    changeover_min INTEGER NOT NULL,
    startup_defect_rate_pct REAL NOT NULL,
    period_label TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS production_routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code TEXT NOT NULL,
    product_code TEXT NOT NULL,
    step_order INTEGER NOT NULL,
    operation_name TEXT NOT NULL,
    workshop_id INTEGER REFERENCES workshops(workshop_id),
    line_id INTEGER REFERENCES lines(line_id),
    machine_id INTEGER REFERENCES machines(machine_id),
    std_cycle_time_sec REAL NOT NULL,
    setup_time_min INTEGER NOT NULL,
    nominal_capacity_per_hour REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS wip_inventory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    shift_id INTEGER REFERENCES shifts(shift_id),
    workshop_id INTEGER REFERENCES workshops(workshop_id),
    line_id INTEGER REFERENCES lines(line_id),
    machine_id INTEGER REFERENCES machines(machine_id),
    route_code TEXT NOT NULL,
    step_order INTEGER NOT NULL,
    wip_qty INTEGER NOT NULL,
    queue_wait_min INTEGER NOT NULL,
    buffer_limit_qty INTEGER NOT NULL,
    actual_throughput_per_hour REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS open_incidents (
    incident_id TEXT PRIMARY KEY,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    shift_id INTEGER REFERENCES shifts(shift_id),
    workshop_id INTEGER REFERENCES workshops(workshop_id),
    line_id INTEGER REFERENCES lines(line_id),
    machine_id INTEGER REFERENCES machines(machine_id),
    downtime_event_id INTEGER REFERENCES downtime_events(id),
    severity TEXT NOT NULL CHECK (severity IN ('low', 'medium', 'high', 'critical')),
    status TEXT NOT NULL CHECK (status IN ('open', 'in_progress', 'mitigated', 'closed')),
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    assigned_to TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS incident_actions (
    action_id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL REFERENCES open_incidents(incident_id),
    machine_id INTEGER REFERENCES machines(machine_id),
    shift_id INTEGER REFERENCES shifts(shift_id),
    applied_at TEXT NOT NULL,
    performed_by TEXT NOT NULL,
    action_type TEXT NOT NULL CHECK (
        action_type IN (
            'repair',
            'adjustment',
            'reallocation',
            'maintenance',
            'material_check',
            'escalation',
            'other'
        )
    ),
    action_description TEXT NOT NULL,
    expected_effect TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'applied'
);
"""


def init_tables(conn: sqlite3.Connection) -> None:
    """Создаёт 6 новых таблиц для инструментов Блока 4."""
    conn.executescript(DDL_NEW_TABLES)
    conn.commit()


def seed_sample_data(conn: sqlite3.Connection) -> None:
    """Добавляет базовые тестовые записи (если таблицы ещё пустые)."""
    cur = conn.cursor()

    cur.execute("SELECT COUNT(*) FROM unit_economics")
    if cur.fetchone()[0] == 0:
        cur.execute(
            """
            INSERT INTO unit_economics (
                workshop_id, line_id, machine_id, product_code,
                unit_price, variable_cost_per_unit, margin_per_unit,
                defect_cost_per_unit, fixed_cost_per_shift,
                downtime_cost_per_hour, currency, effective_from
            ) VALUES (1, 1, NULL, 'PRD-100', 1200.0, 750.0, 450.0, 300.0, 25000.0, 15000.0, 'RUB', '2026-12-01')
            """
        )

    cur.execute("SELECT COUNT(*) FROM capacity_and_demand")
    if cur.fetchone()[0] == 0:
        cur.execute(
            """
            INSERT INTO capacity_and_demand (
                workshop_id, line_id, machine_id, shift_id, product_code,
                line_max_capacity_per_hour, shift_capacity_qty,
                demand_qty, committed_qty, remaining_demand_qty,
                changeover_min, startup_defect_rate_pct, period_label
            ) VALUES (1, 1, NULL, 1, 'PRD-100', 120.0, 960, 1100, 700, 400, 35, 2.5, '2026-12-W50')
            """
        )

    cur.execute("SELECT COUNT(*) FROM production_routes")
    if cur.fetchone()[0] == 0:
        cur.executemany(
            """
            INSERT INTO production_routes (
                route_code, product_code, step_order, operation_name,
                workshop_id, line_id, machine_id,
                std_cycle_time_sec, setup_time_min, nominal_capacity_per_hour
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("RT-A1", "PRD-100", 1, "Заготовка", 1, 1, 1, 25.0, 15, 144.0),
                ("RT-A1", "PRD-100", 2, "Мехобработка", 1, 1, 2, 40.0, 30, 90.0),
                ("RT-A1", "PRD-100", 3, "Контроль и упаковка", 1, 1, 3, 20.0, 10, 180.0),
            ],
        )

    cur.execute("SELECT COUNT(*) FROM wip_inventory")
    if cur.fetchone()[0] == 0:
        cur.executemany(
            """
            INSERT INTO wip_inventory (
                recorded_at, shift_id, workshop_id, line_id, machine_id,
                route_code, step_order, wip_qty, queue_wait_min,
                buffer_limit_qty, actual_throughput_per_hour
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("2026-12-11T10:00:00", 1, 1, 1, 1, "RT-A1", 1, 40, 10, 200, 140.0),
                ("2026-12-11T10:00:00", 1, 1, 1, 2, "RT-A1", 2, 185, 55, 200, 72.0),
                ("2026-12-11T10:00:00", 1, 1, 1, 3, "RT-A1", 3, 15, 5, 150, 175.0),
            ],
        )

    cur.execute("SELECT COUNT(*) FROM open_incidents")
    if cur.fetchone()[0] == 0:
        cur.execute(
            """
            INSERT INTO open_incidents (
                incident_id, opened_at, closed_at, shift_id,
                workshop_id, line_id, machine_id, downtime_event_id,
                severity, status, category, title, description, assigned_to
            ) VALUES (
                'INC-101', '2026-12-11T08:30:00', NULL, 1,
                1, 1, 2, NULL,
                'high', 'open', 'equipment_failure',
                'Падение скорости подачи на станке №2',
                'Рост очереди НЗП перед операцией мехобработки',
                'Мастер смены Петров'
            )
            """
        )

    cur.execute("SELECT COUNT(*) FROM incident_actions")
    if cur.fetchone()[0] == 0:
        cur.execute(
            """
            INSERT INTO incident_actions (
                action_id, incident_id, machine_id, shift_id,
                applied_at, performed_by, action_type,
                action_description, expected_effect, status
            ) VALUES (
                'ACT-101', 'INC-101', 2, 1,
                '2026-12-11T09:15:00', 'Мастер смены Петров', 'adjustment',
                'Калибровка привода подачи и чистка направляющих',
                'Восстановление пропускной способности до 90 шт/ч',
                'applied'
            )
            """
        )

    conn.commit()


if __name__ == "__main__":
    db_path = Path("shop_floor.db")
    with sqlite3.connect(db_path) as connection:
        init_tables(connection)
        seed_sample_data(connection)
