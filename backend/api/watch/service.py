from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import logging
from threading import Event, Lock, Thread
from time import time

from backend.demo_data import ASSUMPTIONS, DEMO_DATE, DEMO_VERSION
from backend.analytics.audit.review import watch_patterns
from backend.analytics.studies import archive_days, day_orders, effect_change
from backend.analytics.repair_history import CONTROLS, hourly_repair, repair_actions
from backend.analytics.shifts.time_windows import ZONE
from backend.tools.base import ToolDependencyError
from .operations import briefing
from .analysis import collect, investigate, model_review, personal_review, render, shift_info
from .models import Template
from .store import Archive

LOG = logging.getLogger(__name__)
DEFAULT = Template(name="Итоги смены")
REPORT_VERSION = 5
REVIEW_UNAVAILABLE = "Модель не завершила авторазбор. Доступен расчёт смены."


class ReviewPaused(Exception):
    pass


def comparable(shift, config):
    profile = config.get("profile", [[config["product"], config["mode"]]] * config["hours"])
    return (all(shift[k] == config[k] for k in ("machine", "shift", "hours"))
            and shift.get("profile") == profile)


def owner_key(session):
    identity = (session.workspace or session.token, session.dataset, tuple(sorted(set(session.scope_ids))))
    return hashlib.sha256(repr(identity).encode()).hexdigest()


def demo_now():
    replay = datetime.combine(DEMO_DATE, datetime.min.time()) + timedelta(hours=16)
    return max(datetime.now(ZONE).replace(tzinfo=None), replay)


def digest(value):
    return hashlib.sha256(repr(value).encode()).hexdigest()


def optional_rows(db, table, sql, args, limit):
    try:
        return db.execute_query(sql, args, allowed_tables=(table,), limit=limit).rows
    except ToolDependencyError:
        return None


def shift_versions(db, schedule):
    baselines = {}
    versions = {}
    for shift in reversed(schedule):
        args = {"shift": shift["shift_id"], "machine": shift["machine_id"],
                "start": shift["start_time"], "end": shift["end_time"]}
        hours = db.execute_query("""
            SELECT h.starts_at,h.ends_at,h.product_code,h.operating_mode,h.planned_qty,
                   p.id,p.actual_qty,p.defect_qty,p.defect_reason
            FROM demo_hourly_plan h LEFT JOIN production_metrics p
            ON p.shift_id=h.shift_id AND p.machine_id=h.machine_id AND p.recorded_at=h.starts_at
            WHERE h.shift_id=:shift AND h.machine_id=:machine ORDER BY h.starts_at
        """, args, allowed_tables=("demo_hourly_plan", "production_metrics"), limit=24)
        events = optional_rows(db, "downtime_events", """
            SELECT * FROM downtime_events WHERE machine_id=:machine AND shift_id=:shift ORDER BY id
        """, args, limit=200)
        signals = optional_rows(db, "demo_signals", """
            SELECT * FROM demo_signals WHERE machine_id=:machine AND recorded_at>=:start
            AND recorded_at<:end ORDER BY recorded_at
        """, args, limit=1440)
        machine = shift["machine_code"]
        baseline = baselines[machine] = digest((baselines.get(machine, REPORT_VERSION), shift, hours.rows))
        versions[shift_slot(shift)] = (
            digest((baseline, events, signals)), bool(signals), events is None or signals is None,
            any(row["actual_qty"] is not None for row in hours.rows),
        )
    return versions


def shift_slot(shift):
    key = str(shift["shift_id"])
    return key if shift["machine_code"] == "S-102" else f"{shift['machine_code']}:{key}"


def applied_actions(db, until):
    return sorted((r for r in repair_actions(db, until) if r["action_id"] in {"R-17", *CONTROLS}),
                  key=lambda r: r["action_id"])


class ShiftWatch:
    def __init__(self, runtime, root, interval=30):
        root.mkdir(parents=True, exist_ok=True)
        self.runtime = runtime
        self.archives = {case: Archive(root / f"{case}-v{DEMO_VERSION}.sqlite") for case in runtime.datasets}
        self.interval = interval
        self.stop = Event()
        self.lock = Lock()
        self.review_lock = Lock()
        self.activity_lock = Lock()
        self.active_chats = 0
        self.chat_version = 0
        self.review_requested = Event()
        self.thread = Thread(target=self._loop, name="shift-watch", daemon=True)
        self.review_thread = Thread(target=self._review_loop, name="shift-review", daemon=True)
        self.patterns = {case: [] for case in runtime.datasets}
        self.health = {case: {"checked": None, "errors": 0} for case in runtime.datasets}

    def start(self):
        if self.interval:
            self.thread.start()
            if self.runtime.agent_first:
                self.review_thread.start()

    def close(self):
        self.stop.set()
        self.review_requested.set()
        if self.thread.is_alive():
            self.thread.join()
        if self.review_thread.is_alive():
            self.review_thread.join()

    @contextmanager
    def chat_request(self):
        with self.activity_lock:
            self.active_chats += 1
            self.chat_version += 1
        try:
            yield
        finally:
            with self.activity_lock:
                self.active_chats -= 1
                if not self.active_chats:
                    self.review_requested.set()

    def _loop(self):
        while not self.stop.is_set():
            self.scan(review=False)
            self.review_requested.set()
            now = datetime.now(ZONE)
            midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            self.stop.wait(min(self.interval, (midnight - now).total_seconds()))

    def _review_loop(self):
        while not self.stop.is_set():
            self.review_requested.wait()
            self.review_requested.clear()
            try:
                self._review_if_idle(demo_now().isoformat())
            except Exception:
                LOG.exception("Cannot process queued shift review")

    def scan(self, now=None, only=None, *, review=True):
        now = now or demo_now()
        if now.tzinfo:
            now = now.astimezone(ZONE).replace(tzinfo=None)
        with self.lock:
            for case, archive in self.archives.items():
                if self.stop.is_set() or only and only != case:
                    continue
                try:
                    errors = self._scan_case(case, archive, now.isoformat())
                except Exception:
                    LOG.exception("Shift scan failed for %s", case)
                    errors = 1
                self.health[case] = {"checked": now.isoformat(), "errors": errors}
        if review and self.runtime.agent_first:
            self._review_if_idle(now.isoformat(), only)

    def _review_if_idle(self, until, only=None):
        with self.activity_lock:
            if self.active_chats or self.stop.is_set():
                return
            version = self.chat_version

        def check_priority():
            with self.activity_lock:
                if self.stop.is_set() or self.active_chats or self.chat_version != version:
                    raise ReviewPaused

        if self.review_lock.acquire(blocking=False):
            try:
                self._review_next_shift(until, only, check_priority)
            finally:
                self.review_lock.release()

    def _review_next_shift(self, until, only, check_priority):
        now = time()
        with self.lock:
            candidates = [
                (case, shift) for case, archive in self.archives.items() if not only or case == only
                for shift in archive.summaries("", "shift", limit=500)
                if shift["end"] <= until and shift["alerts"]
                and (not shift.get("model_review") or shift.get("retry_review_at", now + 1) <= now)
            ]
            if not candidates:
                return
            case, shift = max(candidates, key=lambda item: (not item[1].get("model_review"), item[1]["end"]))
            archive = self.archives[case]
            packet = archive.get("", shift["id"])
        scope = dict(machine_code=shift["machine"], shift_date=shift["day"], shift_type=shift["shift"])
        try:
            review = model_review(self.runtime.datasets[case], case, self.runtime.engine, scope,
                                  shift["alerts"], packet.get("demo_signals") is not None, check_priority)
        except ReviewPaused:
            return
        except Exception:
            LOG.exception("Model review failed for %s shift %s", case, shift["slot"])
            review = None
        with self.lock:
            latest = next((row for row in archive.summaries("", "shift", limit=500) if row["id"] == shift["id"]), None)
            if self.stop.is_set() or not latest or latest["version"] != shift["version"]:
                return
            packet.response.notes = tuple(note for note in packet.response.notes[1:] if note != REVIEW_UNAVAILABLE)
            packet.response.text = packet.response.text.partition("\n")[2].lstrip("\n")
            if review:
                packet.response.text = review.response.text + "\n\nРасчёт смены\n" + packet.response.text
                packet.response.engine = review.response.engine
                packet.response.answer_source = review.response.answer_source
                packet.tables.extend(review.tables)
                for key in ("table_ids", "facts", "source_ids", "trace", "notes"):
                    setattr(packet.response, key, getattr(packet.response, key) + getattr(review.response, key))
                latest["model_review"] = review.response.answer_source
            else:
                packet.response.notes += (REVIEW_UNAVAILABLE,)
                latest["model_review"] = "unavailable"
            files = render(packet, DEFAULT.name, DEFAULT.formats, DEFAULT)
            info = {**shift_info(packet, DEFAULT), "version": latest["version"], "model_review": latest["model_review"]}
            if not review:
                info["retry_review_at"] = time() + 300
            archive.save("", "shift", "", latest["slot"], latest["end"], info, packet, files)

    def _scan_case(self, case, archive, until):
        dataset = self.runtime.datasets[case]
        db = dataset.database
        schedule = db.execute_query("""
            SELECT DISTINCT s.shift_id,s.start_time,s.end_time,s.shift_type,
                            m.machine_code,m.machine_id,m.max_capacity_per_hour
            FROM shifts s JOIN demo_hourly_plan p USING(shift_id) JOIN machines m USING(machine_id)
            WHERE s.end_time<=:until ORDER BY s.end_time DESC,m.machine_code LIMIT 500
        """, {"until": until}, allowed_tables=("shifts", "demo_hourly_plan", "machines"), limit=500)
        errors = 0
        versions = shift_versions(db, schedule.rows)
        seen = {row["slot"]: row for row in archive.summaries("", "shift", limit=500)}
        for slot in schedule.rows:
            if self.stop.is_set():
                return errors
            key = shift_slot(slot)
            version, has_signals, unavailable, has_fact = versions[key]
            errors += int(unavailable)
            if seen.get(key, {}).get("version") == version:
                continue
            if not has_fact and key not in seen:
                continue
            try:
                args = dict(machine_code=slot["machine_code"], shift_date=slot["start_time"][:10],
                            shift_type=slot["shift_type"])
                expected = slot["start_time"][:10] == str(DEMO_DATE) and slot["shift_type"] == "day"
                packet = investigate(dataset, case, args, has_signals or expected or unavailable)
                info = shift_info(packet, DEFAULT)
                if info["end"] != slot["end_time"]:
                    raise ValueError("Shift boundaries do not match")
                files = render(packet, DEFAULT.name, DEFAULT.formats, DEFAULT, eager=False)
                archive.save("", "shift", "", key, info["end"], dict(info, version=version), packet, files)
            except Exception:
                LOG.exception("Cannot investigate %s shift %s", case, key)
                errors += 1
        shifts = [s for s in archive.summaries("", "shift", limit=500) if s["end"] <= until]
        self.patterns[case] = watch_patterns(shifts)
        try:
            self._briefings(archive, case, shifts, schedule.rows, until)
        except Exception:
            LOG.exception("Cannot prepare shift briefing in %s", case)
            errors += 1
        try:
            actions = applied_actions(db, until)
        except ToolDependencyError:
            actions = []
            errors += 1
        for action in actions:
            if self.stop.is_set():
                return errors
            try:
                self._archive_action(archive, dataset, case, action, until)
            except Exception:
                LOG.exception("Cannot evaluate archived decision in %s", case)
                errors += 1
        try:
            self._machine_pairs(archive, dataset, case, until)
        except (ToolDependencyError, ValueError):
            LOG.exception("Cannot compare day shifts in %s", case)
            errors += 1
        for rule in archive.rules():
            if self.stop.is_set():
                return errors
            try:
                if rule["kind"] == "template":
                    self.apply_template(case, rule, shifts)
                else:
                    self._personal_action(archive, case, rule, shifts)
            except Exception:
                LOG.exception("Cannot run watch rule %s", rule["id"])
                errors += 1
        return errors

    def _briefings(self, archive, case, shifts, schedule, until):
        by_slot = {s["slot"]: s for s in shifts}
        days = {}
        for slot in schedule:
            days.setdefault((slot["machine_code"], slot["start_time"][:10]), []).append(slot)
        seen = {r["slot"]: r["version"] for r in archive.summaries("", "briefing", limit=500)}
        for (machine, day), slots in days.items():
            if self.stop.is_set():
                break
            key = day if machine == "S-102" else f"{machine}:{day}"
            entries = [by_slot.get(shift_slot(slot)) for slot in slots]
            available = [entry for entry in entries if entry]
            if not available:
                continue
            midnight = (datetime.fromisoformat(day) + timedelta(days=1)).isoformat()
            closed = until >= midnight
            version = digest((REPORT_VERSION, ASSUMPTIONS["margin_per_unit"], closed,
                              [(s["slot"], s["version"]) if s else None for s in entries]))
            if seen.get(key) == version:
                continue
            packets = [archive.get("", s["id"]) for s in reversed(available)]
            packet = briefing(case, day, packets)
            if len(available) < len(slots):
                packet.response.status = "partial"
                packet.response.notes += (
                    f"Получено {len(available)} из {len(slots)} закрытых смен. "
                    "Сводка обновится после поступления выпуска по остальным сменам.",
                )
            if closed:
                packet.response.notes += ("Подведены итоги дня после 00:00 МСК.",)
            files = render(packet, "Сводка для планёрки", DEFAULT.formats, eager=False)
            meta = dict(day=day, machine=machine, summary=packet.response.text.splitlines()[1], version=version,
                        state=packet.response.status, midnight_snapshot=midnight if closed else None)
            archive.save("", "briefing", "", key, slots[0]["end_time"], meta, packet, files)

    def _machine_pairs(self, archive, dataset, case, until):
        db = dataset.database
        days = db.execute_query("""
            SELECT shift_date,end_time FROM demo_run_calendar WHERE end_time<=:until ORDER BY end_time DESC LIMIT 100
        """, {"until": until}, allowed_tables=("demo_run_calendar",), limit=100)
        seen = {r["slot"]: r["version"] for r in archive.summaries("", "pair")}
        for slot in days.rows:
            if self.stop.is_set():
                break
            day = slot["shift_date"]
            orders = day_orders(db, day)
            version = digest((REPORT_VERSION, slot, orders.rows))
            if seen.get(day) == version:
                continue
            packet = collect(dataset, case, "analyze_production", {"analysis": "mix", "shift_date": day})
            table = packet.tables[0]
            state = "partial"
            if packet.response.status == "ok":
                a, b = table.rows
                raw = a["actual_rate"] - b["actual_rate"]
                adjusted = a["standard_rate"] - b["standard_rate"]
                state = "reversed" if raw * adjusted < 0 else "ok"
            info = dict(day=day, state=state, summary=packet.response.text.split(". ", 1)[-1], version=version)
            files = render(packet, "Сравнение S-102 и S-103", DEFAULT.formats)
            archive.save("", "pair", "", day, slot["end_time"], info, packet, files)

    def _archive_action(self, archive, dataset, case, action, until):
        ref = action["action_id"]
        days = archive_days(dataset.database, action["applied_at"][:10], 10, until)
        existing = {r["slot"]: r for r in archive.summaries("", "review", ref)}
        for n in (3, 10):
            if ref in CONTROLS:
                rows, source, _ = hourly_repair(dataset.database, action, n, until)
                if rows:
                    self._save_action_review(archive, dataset, case, action, n, existing, source,
                                             source[-1]["end_time"], until[:10])
                continue
            if len(days) < n + 3:
                continue
            rows = dataset.database.execute_query(
                "SELECT * FROM demo_runs WHERE shift_date BETWEEN :a AND :b ORDER BY run_id",
                {"a": days[0], "b": days[n + 2]}, allowed_tables=("demo_runs",), limit=64)
            version = digest((REPORT_VERSION, action, days[:n + 3], rows.rows))
            if existing.get(str(n), {}).get("version") == version:
                continue
            packet = collect(dataset, case, "analyze_production",
                             {"analysis": "repair", "action_id": ref, "horizon": n})
            effects = [r["effect_rate"] for r in packet.tables[0].rows]
            state, summary = effect_change(effects)
            if n == 3:
                summary = packet.response.text.split(". ", 1)[-1]
            info = dict(state=state, summary=summary, effects=effects, name=action["action_description"],
                        date=action["applied_at"], version=version, horizon=n)
            files = render(packet, f"Проверка меры {ref} через {n} {'смены' if n == 3 else 'смен'}", DEFAULT.formats)
            archive.save("", "review", ref, str(n), days[n + 2] + "T16:00:00", info, packet, files)

    def _save_action_review(self, archive, dataset, case, action, n, existing, source, end, through):
        ref = action["action_id"]
        version = digest((REPORT_VERSION, action, source))
        if existing.get(str(n), {}).get("version") == version:
            return
        packet = collect(dataset, case, "analyze_production",
                         {"analysis": "repair", "action_id": ref, "horizon": n, "shift_date": through})
        effects = [r["effect_rate"] for r in packet.tables[0].rows]
        state, summary = effect_change(effects)
        if n == 3:
            summary = packet.response.text.split(". ", 1)[-1]
        info = dict(state=state, summary=summary, effects=effects, name=action["action_description"],
                    date=action["applied_at"], version=version, horizon=n,
                    machine=action["machine_code"], control=CONTROLS[ref])
        files = render(packet, f"Проверка меры {ref} · {n} смен", DEFAULT.formats)
        archive.save("", "review", ref, str(n), end, info, packet, files)

    @staticmethod
    def _personal_action(archive, case, rule, shifts):
        owner, ref = rule["owner"], rule["id"]
        config = rule["config"]
        same = [s for s in reversed(shifts) if comparable(s, config)]
        before = [s for s in same if s["end"] <= rule["since"]][-3:]
        after = [s for s in same if s["end"] > rule["since"]]
        existing = {r["slot"]: r for r in archive.summaries(owner, "review", ref)}
        for n in (3, 10):
            if len(after) < n:
                continue
            version = [r["version"] for r in before + after[:n]]
            if existing.get(str(n), {}).get("version") == version:
                continue
            name = config["name"]
            packet, state, summary = personal_review(case, name, before, after[:n])
            info = dict(name=name, state=state, summary=summary, date=rule["since"], horizon=n, version=version,
                        effects=[r["effect_rate"] for r in packet.tables[0].rows], machine=config["machine"])
            files = render(packet, f"{name} через {n} {'смены' if n == 3 else 'смен'}", DEFAULT.formats)
            archive.save(owner, "review", ref, str(n), after[n-1]["end"], info, packet, files)
        return len(after)

    def apply_template(self, case, rule, shifts, manual=False):
        archive = self.archives[case]
        template = Template.model_validate(rule["config"])
        ref, owner = rule["id"], rule["owner"]
        existing = {r["slot"]: r for r in archive.summaries(owner, "custom", ref, 500)}
        last = None
        for shift in shifts:
            if self.stop.is_set():
                break
            if template.shift not in ("all", shift["shift"]) or shift["machine"] != template.machine:
                continue
            if not manual and shift["end"] < rule["since"]:
                continue
            key = shift["slot"]
            template_version = shift["version"]
            if shift.get("model_review"):
                template_version = digest((template_version, shift["model_review"]))
            if existing.get(key, {}).get("version") == template_version:
                last = existing[key]["id"]
            else:
                packet = archive.get("", shift["id"])
                packet.response.notes = packet.response.notes[1:]
                packet.response.text = packet.response.text.partition("\n")[2]
                info = shift_info(packet, template)
                info["layout"] = template.layout
                blank = archive.letterhead(owner, ref) if template.custom else None
                files = render(packet, template.name, template.formats, template, letterhead=blank)
                last = archive.save(owner, "custom", ref, key, shift["end"],
                                    dict(info, version=template_version), packet, files)
            if manual:
                return last
        return last
