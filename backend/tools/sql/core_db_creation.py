from __future__ import annotations

import sqlite3
from pathlib import Path

DDL_CORE_TABLES = """
CREATE TABLE IF NOT EXISTS workshops (
    workshop_id INTEGER PRIMARY KEY AUTOINCREMENT,
    workshop_code TEXT NOT NULL UNIQUE,
    workshop_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lines (
    line_id INTEGER PRIMARY KEY AUTOINCREMENT,
    line_code TEXT NOT NULL UNIQUE,
    workshop_id INTEGER REFERENCES workshops(workshop_id),
    line_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS machines (
    machine_id INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_code TEXT NOT NULL UNIQUE,
    line_id INTEGER REFERENCES lines(line_id),
    workshop_id INTEGER REFERENCES workshops(workshop_id),
    machine_type TEXT NOT NULL,
    max_capacity_per_hour REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS shifts (
    shift_id INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_name TEXT NOT NULL,
    shift_type TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS production_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    shift_id INTEGER REFERENCES shifts(shift_id),
    workshop_id INTEGER REFERENCES workshops(workshop_id),
    line_id INTEGER REFERENCES lines(line_id),
    machine_id INTEGER REFERENCES machines(machine_id),
    planned_qty INTEGER NOT NULL,
    actual_qty INTEGER NOT NULL,
    defect_qty INTEGER NOT NULL,
    defect_reason TEXT,
    order_status TEXT
);

CREATE TABLE IF NOT EXISTS downtime_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id INTEGER REFERENCES machines(machine_id),
    line_id INTEGER REFERENCES lines(line_id),
    shift_id INTEGER REFERENCES shifts(shift_id),
    started_at TEXT NOT NULL,
    ended_at TEXT,
    duration_min INTEGER NOT NULL,
    reason TEXT NOT NULL,
    incident_notes TEXT
);
"""


def create_core_tables(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(DDL_CORE_TABLES)
    conn.commit()


def seed_core_tables(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()

    cur.execute("SELECT COUNT(*) FROM workshops")
    if cur.fetchone()[0] == 0:
        cur.execute(
            "INSERT INTO workshops (workshop_code, workshop_name) VALUES (?, ?)",
            ("WS-1", "Цех сборки №1"),
        )

    cur.execute("SELECT COUNT(*) FROM lines")
    if cur.fetchone()[0] == 0:
        cur.execute(
            "INSERT INTO lines (line_code, workshop_id, line_name) VALUES (?, ?, ?)",
            ("LN-1", 1, "Линия №1"),
        )

    cur.execute("SELECT COUNT(*) FROM machines")
    if cur.fetchone()[0] == 0:
        cur.executemany(
            """
            INSERT INTO machines (
                machine_code, line_id, workshop_id, machine_type, max_capacity_per_hour
            ) VALUES (?, ?, ?, ?, ?)
            """,
            [
                ("M-01", 1, 1, "cutting", 140.0),
                ("M-02", 1, 1, "cnc", 90.0),
                ("M-03", 1, 1, "packing", 180.0),
            ],
        )

    cur.execute("SELECT COUNT(*) FROM shifts")
    if cur.fetchone()[0] == 0:
        cur.executemany(
            """
            INSERT INTO shifts (shift_name, shift_type, start_time, end_time)
            VALUES (?, ?, ?, ?)
            """,
            [
                ("Смена 1 (день)", "day", "08:00", "16:00"),
                ("Смена 2 (вечер)", "evening", "16:00", "00:00"),
                ("Смена 3 (ночь)", "night", "00:00", "08:00"),
            ],
        )

    cur.execute("SELECT COUNT(*) FROM production_metrics")
    if cur.fetchone()[0] == 0:
        cur.executemany(
            """
            INSERT INTO production_metrics (
                recorded_at, shift_id, workshop_id, line_id, machine_id,
                planned_qty, actual_qty, defect_qty, defect_reason, order_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("2026-12-11T10:00:00", 1, 1, 1, 1, 500, 480, 10, "tool_wear", "in_progress"),
                ("2026-12-11T10:00:00", 1, 1, 1, 2, 400, 340, 15, "calibration", "in_progress"),
                ("2026-12-11T10:00:00", 1, 1, 1, 3, 500, 490, 5, "packaging", "completed"),
            ],
        )

    cur.execute("SELECT COUNT(*) FROM downtime_events")
    if cur.fetchone()[0] == 0:
        cur.execute(
            """
            INSERT INTO downtime_events (
                machine_id, line_id, shift_id, started_at, ended_at,
                duration_min, reason, incident_notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                2,
                1,
                1,
                "2026-12-11T08:30:00",
                None,
                45,
                "equipment_failure",
                "Падение скорости подачи на станке M-02",
            ),
        )

    conn.commit()


def init_core_db(db_path: str | Path = "shop_floor.db", *, seed: bool = True) -> None:
    with sqlite3.connect(db_path) as conn:
        create_core_tables(conn)
        if seed:
            seed_core_tables(conn)


if __name__ == "__main__":
    init_core_db("shop_floor.db", seed=True)
