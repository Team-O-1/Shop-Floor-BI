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
DEMO_HISTORY_START = date(2026, 11, 9)
DEMO_BASELINE_START = date(2026, 11, 23)
DEMO_VERSION = 4
DEMO_TIMEZONE = "Europe/Moscow"
DEMO_SHIFT_HOURS = 8
IDLE_EXAMPLE = datetime(2026, 11, 15, 0)
ARCHIVE_SIGNAL_DAY = date(2026, 11, 16)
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
                "product_code TEXT NOT NULL, operating_mode TEXT NOT NULL, "
                "PRIMARY KEY (machine_id, starts_at))"
            )
            conn.execute(
                "CREATE TABLE demo_event_sources (event_id INTEGER PRIMARY KEY REFERENCES downtime_events(id), "
                "doc_id TEXT NOT NULL)"
            )
            conn.execute("INSERT INTO workshops VALUES (1, 'WS-1', 'Механический цех')")
            conn.execute("INSERT INTO lines VALUES (1, 'L-A', 1, 'Линия A')")
            conn.execute("INSERT INTO lines VALUES (2, 'L-B', 1, 'Линия B')")
            conn.execute("INSERT INTO machines VALUES (1, 'S-102', 1, 1, 'cnc', 150)")
            conn.execute("INSERT INTO machines VALUES (3, 'S-104', 2, 1, 'cnc', 120)")
            seed_analytics(conn, case)
            seed_action_history(conn)
            create_delivery_tables(conn)
            conn.execute("CREATE UNIQUE INDEX production_hour ON production_metrics(machine_id, recorded_at)")
            conn.execute("""
                CREATE TABLE demo_machine_states (
                    machine_id INTEGER REFERENCES machines, shift_id INTEGER REFERENCES shifts,
                    started_at TEXT NOT NULL, ended_at TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('running','setup','stopped','idle')),
                    PRIMARY KEY(machine_id,shift_id,started_at))
            """)
            schedule = []
            history_days = (DEMO_DATE - DEMO_HISTORY_START).days
            baseline_offset = (DEMO_DATE - DEMO_BASELINE_START).days
            offsets = (*range(5, -1, -1), *range(baseline_offset, 5, -1),
                       *range(history_days, baseline_offset, -1))
            for offset in offsets:
                day = DEMO_DATE - timedelta(days=offset)
                for shift_type, hour in (("night", 0), ("day", 8)):
                    start = datetime.combine(day, time(hour))
                    end = start + timedelta(hours=DEMO_SHIFT_HOURS)
                    label = f"{day} {'Ночь' if shift_type == 'night' else 'День'}"
                    shift = conn.execute(
                        "INSERT INTO shifts(shift_name, shift_type, start_time, end_time) VALUES (?, ?, ?, ?)",
                        (label, shift_type, start.isoformat(), end.isoformat()),
                    )
                    is_target = offset == 0 and shift_type == "day"
                    schedule.append((shift.lastrowid, start, is_target))
                    if offset <= 1 and shift_type == "day":
                        seed_deliveries(conn, shift.lastrowid, day, case == "late" and is_target)
                    if day < DEMO_BASELINE_START:
                        seed_archive_deliveries(conn, shift.lastrowid, start)
                    good = (125, 125, 0, 0, 112, 118, 120, 120) if is_target else (120,) * DEMO_SHIFT_HOURS
                    plan = 125
                    if day < DEMO_BASELINE_START:
                        plan = 113 if shift_type == "night" else 117
                        base = 112 + day.weekday() - (4 if shift_type == "night" else 0)
                        good = (base - 10, base, base + 1, base + 1, base + 4, base + 4, base, base)
                    for idx, output in enumerate(good):
                        timestamp = (start + timedelta(hours=idx)).isoformat()
                        hour_end = (start + timedelta(hours=idx + 1)).isoformat()
                        conn.execute(
                            "INSERT INTO demo_hourly_plan VALUES (1, ?, ?, ?, ?, ?, ?)",
                            (shift.lastrowid, timestamp, hour_end, plan,
                             "P-2" if offset == 5 else "P-1", "наладка" if offset == 4 else "серия"),
                        )
                        if is_target and case == "missing" and idx == 3:
                            continue
                        quality_spike = is_target and case == "late" and idx in (2, 3)
                        defects = 48 if quality_spike else (2 if output else 0)
                        reason = "калибровка" if quality_spike else None
                        if day < DEMO_BASELINE_START:
                            defects = (idx + day.weekday()) % 4
                            reason = ("Поверхность", "Размер")[idx % 2] if defects else None
                        conn.execute(
                            "INSERT INTO production_metrics "
                            "(recorded_at, shift_id, workshop_id, line_id, machine_id, planned_qty, actual_qty, "
                            "defect_qty, defect_reason, order_status) "
                            "VALUES (?, ?, 1, 1, 1, ?, ?, ?, ?, 'completed')",
                            (timestamp, shift.lastrowid, plan, output, defects, reason),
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
            seed_equipment_history(conn, schedule, case)
            for shift_id, start, _ in schedule:
                complete_delivery_scenarios(conn, shift_id, start)
            seed_shift_repairs(conn, schedule)
            seed_condition_archive(conn, schedule)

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


def seed_shift_repairs(conn, schedule):
    day_slots = {start.date().isoformat(): shift for shift, start, _ in schedule if start.hour == 8}
    for action, machine, line, day, description in (
        ("R-18", 2, 1, "2026-11-12", "Замена датчика подачи"),
        ("R-19", 3, 2, "2026-11-27", "Регулировка привода"),
        ("R-20", 1, 1, "2026-11-20", "Регулировка направляющих"),
    ):
        at = day + "T16:00:00"
        incident = "INC-" + action
        conn.execute("""
            INSERT INTO open_incidents VALUES(?,?,?,?,1,?, ?,NULL,'medium','closed','maintenance',?,?,'Механик')
        """, (incident, day + "T08:00:00", at, day_slots[day], line, machine, description, "Работа завершена"))
        conn.execute("INSERT INTO incident_actions VALUES(?,?,?,?,?,'Механик','repair',?,'Рост темпа','applied')",
                     (action, incident, machine, day_slots[day], at, description))


def seed_equipment_history(conn, schedule, case):
    later_week = date(2026, 11, 30)
    for shift_id, start, is_target in schedule:
        recent = start.date() >= later_week
        older = start.date() < DEMO_BASELINE_START
        for machine, line, plan, good, defects, stops in (
            (2, 1, 110, 102 if recent else 96, 3 if recent else 4, ((60, 100), (90, 120))),
            (3, 2, 90, 84 if recent else 80, 2 if recent else 1, ((100, 120),)),
        ):
            if older:
                good += start.weekday() - (5 if start.hour == 0 else 0)
                defects = 1 + (start.weekday() + machine) % 4
            idle = machine == 3 and start == IDLE_EXAMPLE
            if idle:
                plan = 0
                stops = ()
            for hour in range(DEMO_SHIFT_HOURS):
                left = start + timedelta(hours=hour)
                right = left + timedelta(hours=1)
                if machine == 2:
                    makeup_hours = (0, 2, 3)
                    extra = good // 3 + int(makeup_hours.index(hour) < good % 3) if hour in makeup_hours else 0
                    accepted = 0 if hour == 1 else good + extra
                    rejected = 0 if hour == 1 else defects * (2 if hour == 2 else 1)
                else:
                    accepted = good - 10 if hour == 1 else good + 10 if hour == 2 else good
                    rejected = defects
                if idle:
                    accepted = rejected = 0
                reason = ("Размер", "Поверхность", "Настройка")[hour % 3] if rejected else None
                if machine == 3 and start == datetime(2026, 11, 25, 8) and hour == 1:
                    reason = "калибровка"
                conn.execute("INSERT INTO demo_hourly_plan VALUES(?,?,?,?,?,'P-1','серия')",
                             (machine, shift_id, left.isoformat(), right.isoformat(), plan))
                conn.execute("""
                    INSERT INTO production_metrics(recorded_at,shift_id,workshop_id,line_id,machine_id,
                        planned_qty,actual_qty,defect_qty,defect_reason,order_status)
                    VALUES(?,?,1,?,?,?,?,?,?,'completed')
                """, (left.isoformat(), shift_id, line, machine, plan, accepted, rejected, reason))
            for i, (left, right) in enumerate(stops):
                conn.execute("""
                    INSERT INTO downtime_events VALUES(?,?,?,?,?,?,?,?,NULL)
                """, (10000 + shift_id * 10 + machine * 2 + i, machine, line, shift_id,
                      (start + timedelta(minutes=left)).isoformat(),
                      (start + timedelta(minutes=right)).isoformat(), right - left,
                      "Остановка подачи" if machine == 2 and start == datetime(2026, 11, 25, 8)
                      else "Плановое обслуживание"))
        main = [(0, 120, "running"), (120, 180, "stopped"), (180, 240, "stopped"), (240, 480, "running")]
        if not is_target:
            main = ([(0, 480, "running")] if start.date() == ARCHIVE_SIGNAL_DAY else
                    [(0, 10, "setup"), (10, 480, "running")])
        elif case == "late":
            main = [(0, 480, "running")]
        elif case == "missing":
            main.pop(2)
        states = {
            1: main,
            2: [(0, 60, "running"), (60, 120, "stopped"), (120, 480, "running")],
            3: [(0, 10, "setup"), (10, 100, "running"), (100, 120, "stopped"), (120, 480, "running")],
        }
        if start == IDLE_EXAMPLE:
            states[3] = [(0, 480, "idle")]
        for machine, intervals in states.items():
            conn.executemany("INSERT INTO demo_machine_states VALUES(?,?,?,?,?)", (
                (machine, shift_id, (start + timedelta(minutes=left)).isoformat(),
                 (start + timedelta(minutes=right)).isoformat(), state)
                for left, right, state in intervals
            ))
            if machine != 1 or not is_target:
                seed_archive_signals(conn, machine, start, intervals)


def seed_archive_signals(conn, machine, start, intervals):
    rows = []
    for left, right, state in intervals:
        for minute in range(left, right):
            feed = int(state != "stopped" or machine != 2)
            slow = state == "running" and machine == 3 and 250 <= minute < 270
            active = state == "running"
            cycles = (1 if slow else 2) if active else 0
            speed = (60 if slow else 100) if active else 0
            sensor = None if machine == 2 and 370 <= minute < 380 else cycles
            rows.append((machine, (start + timedelta(minutes=minute)).isoformat(), feed, speed, cycles, sensor))
    conn.executemany("INSERT INTO demo_signals VALUES(?,?,?,?,?,?)", rows)


def seed_analytics(conn: sqlite3.Connection, case: DemoCase) -> None:
    conn.execute("INSERT INTO machines VALUES (2,'S-103',1,1,'cnc',150)")
    conn.execute("""
        CREATE TABLE demo_signals (
            machine_id INTEGER REFERENCES machines, recorded_at TEXT, feed_ready INTEGER,
            speed_pct INTEGER, plc_cycles INTEGER, sensor_cycles INTEGER,
            PRIMARY KEY(machine_id, recorded_at))
    """)
    start = datetime.combine(DEMO_DATE, time(8))
    for minute in range(480):
        if case == "missing" and 180 <= minute < 240:
            continue
        feed = int(case == "late" or not 135 <= minute < 200)
        idle = case != "late" and 120 <= minute < 240
        slow = 260 <= minute < 280
        cycles = 0 if idle else 1 if slow else 2
        speed = 0 if idle else 60 if slow else 100
        sensor = None if 365 <= minute < 375 else cycles
        stamp = start + timedelta(minutes=minute)
        conn.execute("INSERT INTO demo_signals VALUES (1,?,?,?,?,?)",
                     (stamp.isoformat(), feed, speed, cycles, sensor))

    conn.execute("""
        CREATE TABLE demo_runs (
            run_id INTEGER PRIMARY KEY, machine_id INTEGER REFERENCES machines, shift_date TEXT,
            shift_type TEXT, product_code TEXT, hours INTEGER, good_qty INTEGER,
            UNIQUE(machine_id,shift_date,product_code))
    """)
    conn.execute("INSERT INTO open_incidents VALUES ('H-1','2026-11-26T16:00','2026-11-27T15:00',"
                 "NULL,1,1,1,NULL,'medium','closed','maintenance','Износ привода','Вибрация','Механик')")
    conn.execute("INSERT INTO incident_actions VALUES ('R-17','H-1',1,NULL,'2026-11-27T15:00:00',"
                 "'Механик','repair','Замена привода','Рост темпа','applied')")
    conn.execute("CREATE TABLE demo_run_calendar (shift_date TEXT PRIMARY KEY, end_time TEXT NOT NULL)")
    for offset in (-3, -2, -1, *range(1, 11)):
        day = date(2026, 11, 27) + timedelta(days=offset)
        conn.execute("INSERT INTO demo_run_calendar VALUES (?,?)", (day.isoformat(), f"{day}T16:00:00"))
        for machine in (1, 2):
            gain = 0
            if offset > 0:
                gain = 2 if machine == 2 or case == "late" else (10, 12, 14, 12, 10, 8, 6, 2, 2, 2)[offset - 1]
            for product, rate in (("А", 100), ("Б", 50)):
                if case == "missing" and machine == 2 and offset == 3 and product == "Б":
                    continue
                hours = 2 if (machine == 1) == (product == "А") else 6
                conn.execute("INSERT INTO demo_runs VALUES(NULL,?,?,'day',?,?,?)",
                             (machine, day.isoformat(), product, hours, hours * (rate + gain)))


def seed_action_history(conn):
    conn.execute("""
        CREATE TABLE demo_action_history (
            case_id TEXT, machine_id INTEGER REFERENCES machines, product_code TEXT, operating_mode TEXT,
            shift_type TEXT, symptom TEXT, action_description TEXT, applied_at TEXT, shift_date TEXT,
            position INTEGER, hours INTEGER, good_qty INTEGER, PRIMARY KEY(case_id,position))
    """)
    cases = (
        ("M-01", "2026-08-08", "Подача", "Проверка натяжения и замена ролика", [12] * 10),
        ("M-02", "2026-08-24", "Подача", "Повторный пуск без осмотра", [8] * 3 + [3] * 4 + [0] * 3),
        ("M-03", "2026-09-10", "Калибровка", "Калибровка оснастки и контроль первой детали", [10] * 10),
        ("M-04", "2026-09-26", "Калибровка", "Повторная сортировка партии", [0] * 10),
        ("M-05", "2026-10-12", "Подача", "Очистка направляющих", [6] * 3),
    )
    examples = [(1, *case) for case in cases]
    examples.extend((
        (2, "M-06", "2026-10-14", "Подача", "Очистка лотка и проверка подачи", [7] * 10),
        (3, "M-07", "2026-10-21", "Калибровка", "Настройка оснастки и контроль первой детали", [5] * 10),
    ))
    for machine, ref, day, symptom, action, changes in examples:
        for index, gain in enumerate([-2, 0, 2, *changes]):
            position = index - 3 if index < 3 else index - 2
            measured = date.fromisoformat(day) + timedelta(days=position)
            conn.execute("""
                INSERT INTO demo_action_history VALUES (?,?,'P-1','серия','day',?,?,?,?,?,8,?)
            """, (ref, machine, symptom, action, day, measured.isoformat(), position, (100 + gain) * 8))


def create_delivery_tables(conn):
    conn.execute("""
        CREATE TABLE demo_commitments (
            order_code TEXT PRIMARY KEY, machine_id INTEGER REFERENCES machines, shift_id INTEGER REFERENCES shifts,
            product_code TEXT NOT NULL, due_at TEXT NOT NULL, ordered_qty INTEGER NOT NULL CHECK(ordered_qty>0),
            penalty_rate INTEGER NOT NULL CHECK(penalty_rate>=0),
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','completed','cancelled')))
    """)
    conn.execute("""
        CREATE TABLE demo_support (
            shift_id INTEGER REFERENCES shifts, machine_id INTEGER REFERENCES machines,
            resource TEXT, product_code TEXT NOT NULL, available_at TEXT NOT NULL, available_until TEXT NOT NULL,
            lead_min INTEGER NOT NULL CHECK(lead_min>=0), supply_limit INTEGER NOT NULL CHECK(supply_limit>=0),
            rate_per_hour INTEGER NOT NULL CHECK(rate_per_hour>=0),
            activation_cost INTEGER NOT NULL CHECK(activation_cost>=0),
            clearance TEXT NOT NULL, base_machine_id INTEGER NOT NULL REFERENCES machines,
            PRIMARY KEY(shift_id,base_machine_id,resource))
    """)


def seed_archive_deliveries(conn, shift_id, start):
    end = start + timedelta(hours=DEMO_SHIFT_HOURS)
    batch = f"{start:%Y%m%d}{int(start.hour > 0)}"
    for number, (machine, lead, quantity, penalty, status) in enumerate((
        (1, 1, 620 + 10 * start.weekday(), 120, "active"),
        (1, 0, 320, 80, "active"),
        (2, 0, 450, 90, "active"),
        (2, 1, 90, 90, "completed"),
        (3, 0, 400, 100, "active"),
        (3, 1, 50, 100, "cancelled"),
    ), 1):
        if machine == 3 and start == IDLE_EXAMPLE:
            continue
        due = end - timedelta(hours=lead)
        conn.execute("INSERT INTO demo_commitments VALUES(?,?,?,'P-1',?,?,?,?)",
                     (f"Z-{batch}{number}", machine, shift_id, due.isoformat(), quantity, penalty, status))
    available = end - timedelta(hours=2)
    conn.executemany("INSERT INTO demo_support VALUES(?,?,?,'P-1',?,?,?,?,?,?,?,1)", (
        (shift_id, 1, "Склад", available.isoformat(), end.isoformat(), 20, 100, 0, 3000, "Доступен"),
        (shift_id, 2, "Резерв", available.isoformat(), end.isoformat(), 15, 180, 110, 7000, "Занят заказами"),
    ))


def seed_deliveries(conn, shift_id, day, hold):
    batch = 400 if day == DEMO_DATE else 300
    for i, (clock, qty, charge) in enumerate((("15:00", 550, 100), ("15:30", 160, 200), ("16:00", 290, 80)), 1):
        conn.execute("INSERT INTO demo_commitments VALUES(?,1,?,'P-1',?,?,?,'active')",
                     (f"Z-{batch+i}", shift_id, f"{day}T{clock}:00", qty, charge))
    for machine, i, status, qty in ((1, 4, "completed", 80), (1, 5, "cancelled", 120),
                                    (2, 6, "active", 440), (3, 7, "active", 360)):
        conn.execute("INSERT INTO demo_commitments VALUES(?,?,?,'P-1',?,?,80,?)",
                     (f"Z-{batch+i}", machine, shift_id, f"{day}T16:00:00", qty, status))
    for machine, name, lead, limit, rate, cost, status in (
        (1, "Склад", 25, 120, 0, 6400, "Ожидает ОТК" if hold else "Доступен"),
        (2, "Резерв", 15, 200, 120, 9000, "Доступен"),
    ):
        conn.execute("INSERT INTO demo_support VALUES(?,?,?,'P-1',?,?,?,?,?,?,?,1)",
                     (shift_id, machine, name, f"{day}T14:00:00", f"{day}T16:00:00", lead, limit, rate, cost, status))


def complete_delivery_scenarios(conn, shift_id, start):
    end = start + timedelta(hours=DEMO_SHIFT_HOURS)
    window = ((end - timedelta(hours=2)).isoformat(), end.isoformat())
    for machine, reserve in ((1, 2), (2, 3), (3, 1)):
        if machine == 3 and start == IDLE_EXAMPLE:
            continue
        product, plan = conn.execute(
            "SELECT product_code, SUM(planned_qty) FROM demo_hourly_plan WHERE shift_id=? AND machine_id=?",
            (shift_id, machine),
        ).fetchone()
        exists = conn.execute("SELECT 1 FROM demo_commitments WHERE shift_id=? AND machine_id=?",
                              (shift_id, machine)).fetchone()
        if not exists:
            batch = f"{start:%Y%m%d}{int(start.hour > 0)}{machine}"
            conn.executemany("INSERT INTO demo_commitments VALUES(?,?,?,?,?,?,?,'active')", (
                (f"Z-{batch}1", machine, shift_id, product, (end - timedelta(hours=1)).isoformat(), plan * 2 // 3, 120),
                (f"Z-{batch}2", machine, shift_id, product, end.isoformat(), plan - plan * 2 // 3, 80),
            ))
        capacity, reserved_plan = conn.execute("""
            SELECT m.max_capacity_per_hour,MAX(h.planned_qty) FROM machines m
            JOIN demo_hourly_plan h USING(machine_id) WHERE m.machine_id=? AND h.shift_id=? AND h.starts_at>=?
        """, (reserve, shift_id, window[0])).fetchone()
        reserve_rate = max(0, min(25, capacity - reserved_plan))
        conn.executemany("""
            INSERT OR IGNORE INTO demo_support VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            (shift_id, machine, "Склад", product, *window, 20, 100, 0, 3000, "Доступен", machine),
            (shift_id, reserve, "Резерв", product, *window, 15, 150, reserve_rate, 7000,
             "Доступен" if reserve_rate else "Занят заказами", machine),
        ))


def seed_condition_archive(conn, schedule):
    import random
    rng = random.Random(73021)
    conn.execute("""
        CREATE TABLE demo_condition (
            machine_id INTEGER REFERENCES machines, assessed_at TEXT, vibration REAL,
            alarm_count INTEGER, observed_until TEXT, failed_next_shift INTEGER,
            PRIMARY KEY(machine_id, assessed_at)
        )
    """)
    first = datetime.combine(DEMO_HISTORY_START, time())
    for machine in (1, 2, 3):
        readings = []
        for days in range(150, 0, -1):
            for hour in (0, 8):
                start = first - timedelta(days=days) + timedelta(hours=hour)
                high = rng.random() < .32
                amplitude = round(rng.uniform(4.6, 8) if high else rng.uniform(.7, 4.3), 2)
                alarms = rng.randint(2, 6) if high else rng.randint(0, 1)
                failure = int(rng.random() < (.30 if high else .04))
                readings.append((machine, start.isoformat(), amplitude, alarms,
                                 (start + timedelta(hours=8)).isoformat(), failure))
        for _, start, target in schedule:
            high = target and machine == 1 or rng.random() < .16 and not target
            readings.append((machine, (start+timedelta(hours=8)).isoformat(), 5.2 if high else 2.4,
                             3 if high else 0, None, None))
        conn.executemany("INSERT INTO demo_condition VALUES(?,?,?,?,?,?)", readings)
