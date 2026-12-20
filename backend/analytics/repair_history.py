from collections import defaultdict

from backend.tools.base import ToolError

CONTROLS = {"R-18": "S-104", "R-19": "S-102", "R-20": "S-103"}


def repair_actions(db, until, action_id=None, machine=None):
    return db.execute_query("""
        SELECT a.action_id,a.applied_at,a.action_description,a.shift_id,m.machine_code,s.shift_type
        FROM incident_actions a JOIN machines m USING(machine_id) LEFT JOIN shifts s USING(shift_id)
        WHERE a.status='applied' AND a.action_type='repair' AND a.applied_at<=:until
            AND (:action IS NULL OR a.action_id=:action)
            AND (:machine IS NULL OR m.machine_code=:machine)
        ORDER BY a.applied_at DESC,a.action_id LIMIT 100
    """, {"until": until, "action": action_id, "machine": machine},
        allowed_tables=("incident_actions", "machines", "shifts"), limit=100).rows


def hourly_repair(db, action, horizon, until):
    machine, control = action["machine_code"], CONTROLS[action["action_id"]]
    result = db.execute_query("""
        SELECT s.shift_id,s.shift_name,s.start_time,s.end_time,m.machine_code,h.starts_at,
               h.product_code,h.operating_mode,p.actual_qty,p.id AS production_id
        FROM demo_hourly_plan h JOIN shifts s USING(shift_id) JOIN machines m USING(machine_id)
        LEFT JOIN production_metrics p ON p.shift_id=h.shift_id AND p.machine_id=h.machine_id
            AND p.recorded_at=h.starts_at
        WHERE m.machine_code IN (:machine,:control) AND s.shift_type=:kind AND s.end_time<=:until
        ORDER BY s.start_time,h.starts_at
    """, {"machine": machine, "control": control, "kind": action["shift_type"], "until": until},
        allowed_tables=("demo_hourly_plan", "shifts", "machines", "production_metrics"), limit=2000)
    if result.truncated:
        raise ToolError("Архив слишком велик. Ограничьте период проверки ремонта.", status="no_data")
    slots = defaultdict(lambda: defaultdict(list))
    for row in result.rows:
        slots[row["shift_id"]][row["machine_code"]].append(row)
    same = slots.get(action["shift_id"], {})
    if not same.get(machine) or not same.get(control):
        return [], [], 0
    profiles = {code: [(r["product_code"], r["operating_mode"]) for r in same[code]]
                for code in (machine, control)}
    before, after = [], []
    for slot, pair in slots.items():
        if slot == action["shift_id"] or any(
            [(r["product_code"], r["operating_mode"]) for r in pair.get(code, ())] != profiles[code]
            for code in profiles
        ):
            continue
        if pair[machine][0]["end_time"] <= action["applied_at"]:
            before.append(pair)
        elif pair[machine][0]["start_time"] >= action["applied_at"]:
            after.append(pair)
    count = len(after)
    if len(before) < 3 or count < horizon:
        return [], [], count

    def pace(rows):
        if any(r["actual_qty"] is None for r in rows):
            return None
        return sum(r["actual_qty"] for r in rows) / len(rows)

    before, after = before[-3:], after[:horizon]
    base = {}
    for code in profiles:
        values = [pace(pair[code]) for pair in before]
        base[code] = None if None in values else sum(values) / 3
    rows = []
    for pair in after:
        a, b = pace(pair[machine]), pace(pair[control])
        effect = None if None in (a, b, *base.values()) else round((a - base[machine]) - (b - base[control]), 2)
        rows.append(dict(shift_date=pair[machine][0]["start_time"][:10], repaired_rate=a, control_rate=b,
                         base_a=base[machine], base_b=base[control], effect_rate=effect))
    raw = [dict(r, action_id=action["action_id"])
           for pair in (*before, *after) for code in profiles for r in pair[code]]
    return rows, raw, count
