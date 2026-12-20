from datetime import date, timedelta
from statistics import mean
from time import monotonic
from uuid import uuid4
import re

from backend.analytics.audit.period import METHOD, equipment, load_period, pareto, shifts, signals, total
from backend.analytics.shifts.losses import METHOD as BALANCE
from backend.analytics.orders.optimization import optimize, thresholds
from backend.analytics.audit.review import condition_risk, program, recurring
from backend.analytics.repair_history import CONTROLS, hourly_repair, repair_actions
from backend.analytics.studies import effect_change
from backend.demo_data import DEMO_DATE, DEMO_HISTORY_START
from backend.llm.errors import LLMError, describe_failure
from backend.llm.contracts import Fact, ToolCall, TraceEvent
from backend.tools._query_helpers import resolve_authorized_scope
from backend.tools.base import ScopeRequest, ToolError
from backend.tools.ports import StoredResultTable

from ..schemas import QueryResponse
from .intents import order_call

AUDIT = re.compile(r"проведи производственный анализ|разберись.*(?:план|производств)|аудит|"
                   r"глубок\w* расследован|скрыты\w+ потер|возможности улучшен|"
                   r"подготовь меня к планерк|найденные проблемы|\b(?:oee|оее|mtbf|mttr|spc|abc)\b|парето|"
                   r"контрольн\w+ карт|теплов\w+ карт|качество прогноз|резервы производительност|"
                   r"финансов\w+ (?:анализ|отчет)|программ\w+ улучшени|узк\w+ мест|(?:прогноз\w*|риск) (?:отказ|полом)|"
                   r"ишикав|исикав|5 почему|отчет.*(?:недел|месяц).*станк|"
                   r"найди.*причин.*(?:деньг|ремонт)|(?:убытк|потер).*в деньгах")
LIMITS = re.compile(r"границ\w* решени|порог\w* (?:решени|выпуск)|минимальн\w* темп|"
                    r"сколько.*за пропущенн\w+ час.*(?:склад|резерв)|когда.*отказаться от склада")
SCHEDULE = re.compile(r"оптимиз\w* (?:план|расписан|заказ)|перераспредел\w* заказ|график ганта|диаграмм\w* ганта")
IMPORT = re.compile(r"загруженн\w* (?:файл|таблиц|excel|данн)|сверь импорт|анализ импорта")
FOLLOW = re.compile(r"^(?:(?:а |теперь )?(?:только |для |по ))?(?:ночн\w*|дневн\w*|s-\d{3}|все станки|все смены|"
                    r"без фильтрации по сменам|"
                    r"(?:маржа|цена меры|бюджет|возврат|цена брака|цена наладки) \d+(?:[.,]\d+)?%?|"
                    r"за (?:последн\w+ )?\d+ д\w+)(?: смен\w*)?[?.! ]*$")


def parameters(text, prior, planning=False):
    dates = re.findall(r"\b\d{4}-\d\d-\d\d\b", text)
    if len(dates) > 2 or re.search(r"вчера|завтра|сегодня|прошл\w+ месяц", text):
        raise ValueError("Укажите конкретные даты демоархива с 09.11.2026 по 11.12.2026.")
    try:
        end = date.fromisoformat(dates[-1]) if dates else date.fromisoformat(prior.get("end", str(DEMO_DATE)))
        length = re.search(r"(\d+|две|двух|три|четыре|одну)\s*(дней|дн[яе]|недел)", text)
        days = 30 if "месяц" in text else 7 if "недел" in text else 14
        if "планерк" in text and not length and "недел" not in text and "месяц" not in text:
            days = 1
        if not dates and "прошл" in text and "недел" in text:
            end -= timedelta(days=end.weekday()+1)
        if length:
            count = {"две": 2, "двух": 2, "три": 3, "четыре": 4, "одну": 1}.get(length[1])
            days = (count or int(length[1])) * (7 if length[2].startswith("недел") else 1)
        if planning or len(dates) == 1 and not length and "недел" not in text and "месяц" not in text:
            days = 1
        start = end - timedelta(days=days-1)
        if len(dates) == 2:
            start = date.fromisoformat(dates[0])
        elif not dates and not length and prior:
            start = date.fromisoformat(prior["start"])
    except (ValueError, OverflowError):
        raise ValueError("Проверьте даты и длительность периода.") from None
    if not DEMO_HISTORY_START <= start <= end <= DEMO_DATE or planning and start != end:
        raise ValueError("Выберите " + ("один день" if planning else "период") + " с 09.11.2026 по 11.12.2026.")
    codes = set(re.findall(r"\b[sс][ -]?(\d{3})\b", text))
    if len(codes) > 1:
        raise ValueError("Выберите один станок или всю доступную область.")
    filters = dict(prior.get("filters", {}))
    if "все станки" in text:
        filters.pop("machine_code", None)
    if codes and not planning:
        filters["machine_code"] = "S-" + next(iter(codes))
    line = re.search(r"\bl-([a-z])\b", text)
    if line:
        filters["line_code"] = line[0].upper()
    if planning and ("ночн" in text and "дневн" in text or "все смены" in text):
        raise ValueError("Выберите одну смену для расписания, дневную или ночную.")
    if "ночн" in text and "дневн" in text or "все смены" in text or "без фильтрации по сменам" in text:
        filters.pop("shift_type", None)
    elif "ночн" in text or "дневн" in text or planning:
        filters["shift_type"] = "night" if "ночн" in text else "day"
    return start, end, filters, "S-" + next(iter(codes)) if codes else ""


def number(text, key, default, limit=1000000):
    match = re.search(key + r"\s*(?:=|по|в|на|—)?\s*([-−]?\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d+)?)", text)
    if not match:
        return default
    value = float("".join(match[1].split()).replace(",", ".").replace("−", "-"))
    if not 0 <= value <= limit:
        raise ValueError(f"Допустимые значения параметра от 0 до {limit}.")
    return value


class Research:
    def __init__(self, dataset, session, context):
        self.ds = dataset
        self.session = session
        self.ctx = context
        self.tables = []
        self.notes = []
        self.lines = []
        self.steps = []
        self.facts = []
        self.started = monotonic()
        self.inspected = set()
        self.settings = {}
        self.period = ""
        self.title = "Производственный аудит"
        self.focus = {}

    def add(self, name, title, rows, method="", **metadata):
        if not rows:
            return
        table = StoredResultTable(result_id="audit_" + uuid4().hex, period=self.period, source_tool=name,
                                  columns=tuple(rows[0]), rows=tuple(rows),
                                  metadata=dict(title=title, method=method, **metadata))
        self.tables.append(table)
        return table

    def finding(self, label, value, source):
        self.lines.append(f"{label} — {value}")
        self.facts.append(Fact(fact_id="fact_" + uuid4().hex, label=label, value=value,
                               source_ids=(source.result_id,)))

    def step(self, title, table=None, status="ok"):
        self.steps.append(TraceEvent(tool=title, result_id=table.result_id if table else None, status=status,
                                     arguments={"period": self.period}))
        self.session.progress = [step.tool for step in self.steps]

    def response(self):
        self.tables = list({t.result_id: t for t in self.tables}.values())
        primary = self.tables[0]
        self.tables[0] = primary.model_copy(update={"metadata": {
            **primary.metadata, "source_result_ids": [t.result_id for t in self.tables[1:]],
            "scope": self.focus, "study": self.settings,
        }})
        for table in self.tables:
            self.ds.store.save_result(table, context=self.ctx)
        ids = tuple(t.result_id for t in self.tables)
        origin = {"import_summary": "uploaded", "journal": "personal"}.get(self.tables[0].source_tool, "synthetic_demo")
        return QueryResponse(data_origin=origin, status="partial" if self.notes else "ok", text="\n\n".join(self.lines),
                             facts=tuple(self.facts), notes=tuple(dict.fromkeys(self.notes)), table_ids=ids,
                             source_ids=ids, trace=tuple(self.steps), engine="demo", dataset=self.session.dataset,
                             answer_source="tool")

    def boundary(self, args):
        self.title = "Границы решения по заказам"
        text, data, notes = thresholds(self.ds.database, self.ctx, args)
        self.notes.extend(notes)
        self.period = text.split(". Учтено")[0]
        main = self.add("thresholds", self.title, data.pop("thresholds"),
                        "Перебор целых значений с учётом сроков каждого заказа. Отдельно сравниваем "
                        "минимум штрафов с затратами и самый дешёвый план без опозданий.")
        self.finding("Условие выбора", text, main)
        for key, rows in data.items():
            self.add(key, key, rows)
        self.step("Проверены сроки и варианты ресурсов", main)
        self.settings = {**args, "analysis": "thresholds"}
        self.focus = {k: args[k] for k in ("machine_code", "shift_date", "shift_type")}

    def schedule(self, text, hours, orders, blocked):
        self.title = "Расписание заказов"
        down = int(60 * number(text, r"(?:недоступ\w*|простой)", 0, 24))
        if re.search(r"(?:недоступ\w*|простой)\s*(?:на\s*)?\d+(?:[.,]\d+)?\s*мин", text):
            raise ValueError("Укажите часы недоступности с начала смены, например «S-102 недоступен 0,5 часа».")
        if down and not blocked:
            raise ValueError("Укажите станок, недоступный с начала смены.")
        if blocked and not down:
            raise ValueError("Укажите недоступность в часах, например «S-102 недоступен 4 часа».")

        def integer(key, default, limit):
            value = number(text, key, default, limit)
            if value != int(value):
                raise ValueError(f"Задайте целое число для параметра «{key}».")
            return int(value)

        setup = integer("наладка", 10, 120)
        staff = integer("операторов", 3, 10)
        material = integer("заготовок", 100000, 100000)
        extra = integer("сверхурочно", 60, 180)
        cost = integer("ставка", 20, 10000)
        if not staff or not orders:
            raise ValueError("Нужны активные заказы и хотя бы один оператор.")
        try:
            plans, jobs = optimize(hours, orders, blocked, down, setup, staff, material, extra, cost)
        except ModuleNotFoundError:
            raise ToolError("Для расписания установите зависимости проекта с OR-Tools.", status="no_data") from None
        method = (f"Расчёт от начала смены. {blocked or 'Оборудование'} недоступно {down} мин с начала. "
                  f"Операторов {staff}, наладка на партию {setup} мин, заготовок {material}, "
                  f"сверхурочно до {extra} мин по {cost} ₽ за минуту. Паспортная скорость, без брака. "
                  "Допуск по изделию из плана. Партию засчитываем целиком в момент окончания. "
                  "Сначала минимизируем остаток, затем штрафы с доплатой, затем число партий.")
        main = self.add("schedule_plans", self.title, plans, method)
        self.add("schedule_jobs", "График партий", jobs, method)
        self.add("demo_commitments", "Заказы", orders)
        self.add("schedule_inputs", "Нормативы", [{k: h[k] for k in ("machine_code", "product_code",
                 "max_capacity_per_hour", "start_time", "end_time")} for h in hours])
        self.step("Проверены доступность, материалы и очередь", main)
        best = plans[0]
        self.finding("Лучший найденный план", f"{best['scenario']}, затраты {best['total_cost']} ₽. "
                     f"Опоздает {best['late_qty']} шт., останется {best['unfinished']} шт.", main)
        self.lines.append(method + " Реальное расписание не менялось.")
        self.step("Независимо сверены пересечения, выпуск и штрафы", main)
        if any(row["outcome"] != "Оптимум" for row in plans) or len(plans) < 2+bool(extra):
            self.notes.append("Поиск ограничен по времени. Оптимальность всех вариантов не подтверждена.")

    def investigate(self, worst):
        key = worst["machine_code"], worst["shift_name"]
        if key in self.inspected:
            return
        self.inspected.add(key)
        self.focus = dict(machine_code=worst["machine_code"], shift_date=worst["shift_name"][:10],
                          shift_type=worst["shift_type"])
        call = ToolCall(name="analyze_production", arguments={"analysis": "telemetry", **self.focus})
        result = self.ds.gateway.execute(call, self.ctx)
        table = self.ds.store.get_result(result.result_id, context=self.ctx)
        if not table or not table.rows:
            self.notes.append("Нет минутных данных для смены с наибольшим дефицитом.")
            self.step("Поминутная проверка недоступна", status="incomplete")
            return
        self.tables.append(table)
        for rid in table.metadata.get("source_result_ids", []):
            source = self.ds.store.get_result(rid, context=self.ctx)
            if source:
                self.tables.append(source)
        self.step("Минутные сигналы · "+table.period, table, result.status)
        if result.status != "ok":
            self.notes.extend(result.notes or ["Телеметрия неполная."])
        if result.facts:
            self.finding("Проверка по минутам", str(result.facts[0].value), table)

    def deeper(self, text, metrics, full, worst):
        checks = [mode for mode, pattern in (("orders", "заказ|штраф|срок|планерк"), ("forecast", "прогноз"),
                                             ("defects", "брак|качест"), ("stops", "просто|надежн"))
                  if re.search(pattern, text)]
        if self.ds.llm:
            try:
                plan = self.ds.llm.intent_parser.audit_plan(text, self.period, metrics)
                priority = {"quality": "качество", "output": "выпуск", "reliability": "надёжность",
                            "cost": "затраты"}[plan.priority]
                self.step("План модели · "+priority)
                checks = list(dict.fromkeys([*checks, *plan.additional]))
            except LLMError as error:
                self.step("Расчёт по стандартному плану", status="incomplete")
                self.notes.append(describe_failure(error))
        if not checks:
            checks = ["orders", "defects"]
        for mode in checks[:4]:
            if monotonic()-self.started > 30:
                self.notes.append("Дополнительные проверки ограничены по времени.")
                break
            if mode in {"defects", "stops"}:
                key = "defect_rate_pct" if mode == "defects" else "downtime_min"
                unit = "%" if mode == "defects" else "мин"
                focus = max((r for r in full if r[key] is not None), key=lambda r: r[key], default=None)
                if not focus:
                    self.notes.append("Недостаточно данных для ранжирования смен.")
                    continue
                batch = next(t for t in self.tables if t.source_tool == "audit_shifts")
                self.finding("Наибольшая доля брака" if mode == "defects" else "Максимум простоя",
                             f"{focus['machine_code']} · {focus['shift_name']} — {focus[key]:g} {unit}.", batch)
                if focus is not worst:
                    previous = self.focus
                    try:
                        self.investigate(focus)
                    finally:
                        self.focus = previous
                continue
            args = dict(self.focus, analysis=mode)
            call = ToolCall(name="analyze_production", arguments=args)
            outcome = self.ds.gateway.execute(call, self.ctx)
            table = self.ds.store.get_result(outcome.result_id, context=self.ctx)
            title = "Риски заказов худшей смены" if mode == "orders" else "Прогноз до закрытия худшей смены"
            if not table or not table.rows:
                self.notes.append(title+" — нет данных для среза за два часа до окончания.")
                self.step(title, status="no_data")
                continue
            self.tables.append(table)
            for rid in table.metadata.get("source_result_ids", []):
                source = self.ds.store.get_result(rid, context=self.ctx)
                if source:
                    self.tables.append(source)
            if outcome.facts:
                self.finding(title, str(outcome.facts[0].value), table)
            self.step(title, table, outcome.status)
            self.notes.extend(outcome.notes)

    def repairs(self, machines, end):
        db = self.ds.database
        until = str(end)+"T23:59:59"
        evidence, findings, observations = [], [], []
        for machine in machines:
            if monotonic()-self.started > 12:
                self.notes.append("Исчерпан бюджет времени для проверки мер.")
                break
            for action in repair_actions(db, until, machine=machine):
                key = action["action_id"]
                if key not in CONTROLS:
                    continue
                try:
                    resolve_authorized_scope(self.ctx, ScopeRequest(machine_code=CONTROLS[key]), db=db)
                except ToolError:
                    self.notes.append("Для части ремонтов отсутствует доступ к контрольному станку.")
                    continue
                for horizon in (3, 10):
                    rows, raw, count = hourly_repair(db, action, horizon, until)
                    effects = [r["effect_rate"] for r in rows]
                    available = bool(rows) and None not in effects
                    if available:
                        evidence.extend(raw)
                        observations.extend(dict(action_id=key, horizon=horizon, **r) for r in rows)
                    findings.append(dict(machine_code=machine, action_id=key, control_machine=CONTROLS[key],
                                         applied_at=action["applied_at"], horizon=horizon, shift_count=count,
                                         effect_rate=round(mean(effects), 2) if available else None,
                                         outcome=(effect_change(effects)[1] if horizon == 10 else "Раннее наблюдение")
                                         if available else "Недостаточно данных"))
        table = self.add("audit_repairs", "Ремонт до конца выбранного периода", findings,
                         "Изменение темпа относительно трёх сопоставимых смен базы за вычетом изменения "
                         "на контрольном станке. Учитывается история до начала отчётного периода.")
        self.add("audit_effects", "Измерения эффекта", observations)
        self.add("repair_hours", "Почасовые записи для ремонта", evidence)
        if table:
            available = [r for r in findings if r["effect_rate"] is not None]
            self.finding("Меры с контрольной группой", " ".join(
                f"{r['action_id']} за {r['horizon']} смен {r['effect_rate']:+g} шт/ч." for r in available)
                or "Недостаточно сопоставимых смен.", table)
            if len(available) < len(findings):
                self.notes.append("Часть проверок ремонта ожидает сопоставимых смен.")
        self.step("Проверка мер через 3 и 10 смен", table, "ok" if table else "no_data")

    def run(self, text, prior):
        planning = bool(SCHEDULE.search(text))
        if "планерк" in text:
            self.title = "К планёрке · итоги производства"
        start, end, filters, blocked = parameters(text, prior, planning)
        self.period = f"{start} — {end} · " + " · ".join([
            filters.get("machine_code", filters.get("line_code", "Доступные станки")),
            {"day": "День", "night": "Ночь"}.get(filters.get("shift_type"), "Все смены"), "МСК"])
        hours, events, states, orders, notes = load_period(self.ds.database, self.ctx, start, end, filters)
        days_found = {h["start_time"][:10] for h in hours}
        if len(days_found) != (end-start).days+1:
            self.notes.append("В расписании есть пропущенные дни. Сверьте календарь смен.")
        self.step("Проверены период и доступ к оборудованию")
        self.notes.extend(notes)
        if planning:
            return self.schedule(text, hours, orders, blocked)
        prices = {k: number(text, key, prior.get("prices", {}).get(k, default)) for k, key, default in (
            ("margin", "марж[аеуы]?", 150), ("scrap", "цена брака", 40), ("setup", "цена наладки", 25))}
        previous_prices = prior.get("prices", {})
        cost = number(text, "цена меры", previous_prices.get("investment", 5000))
        recovery = number(text, "возврат", previous_prices.get("recovery", 25), 100)
        budget = number(text, "бюджет", previous_prices.get("budget", 50000), 1000000000)
        prices.update(investment=cost, recovery=recovery, budget=budget)
        self.settings = dict(analysis="audit", start=str(start), end=str(end), filters=filters, prices=prices)
        records, ledger = shifts(hours, events, states)
        full = [r for r in records if r["actual_qty"] is not None]
        if len(full) < len(records):
            self.notes.append(f"Из итогов исключены неполные смены станков — {len(records)-len(full)}.")
        if any(r["conflict"] for r in records):
            self.notes.append("Есть противоречия мощности и простоев. Сверьте время регистрации выпуска.")
        if any(r["running_min"] is None or r["downtime_min"] is None for r in records):
            self.notes.append("Часть состояний или интервалов не покрывает смену.")
        metrics = equipment(records, prices)
        method = (METHOD + f" Маржа {prices['margin']:g} ₽/шт. × положительный итоговый дефицит станка, "
                  f"брак по {prices['scrap']:g} ₽/шт., наладка по {prices['setup']:g} ₽/мин. "
                  "MAE — средняя абсолютная ошибка прогноза по двум закрытым часам за два часа до конца.")
        main = self.add("audit", self.title, metrics, method, prices=prices, filters=filters)
        summary = self.add("audit_shifts", "Покрытие и смены", records, BALANCE)
        self.add("audit_ledger", "Почасовой баланс", ledger, BALANCE)
        self.add("audit_hours", "План и исходные записи", hours)
        self.add("downtime_events", "Журнал простоев", events)
        self.add("demo_machine_states", "Состояния", states)
        self.step("Сверены план и факт", summary, "ok" if len(full) == len(records) else "incomplete")
        self.lines.append(self.period)
        if not full:
            self.finding("Нет полной смены", records[0]["next_step"], summary)
            return
        self.finding("Покрытие", f"{len(full)} из {len(records)} смен станков. "
                     f"Годные {total(full, 'actual_qty')} из {total(full, 'planned_qty')} шт., "
                     f"брак {total(full, 'defect_qty')} шт.", main)
        worst = max(full, key=lambda r: (r["gap_qty"], r["shift_name"]))
        self.finding("Максимальный разрыв", f"{worst['machine_code']} · {worst['shift_name']}. "
                     f"План минус годные {worst['gap_qty']} шт. {worst['outcome']} {worst['next_step']}", summary)
        if worst["stop_qty"] is not None:
            self.finding("Баланс этой смены", f"Брак в дефиците {worst['quality_qty']:g} шт., "
                         f"простой по плановому темпу {worst['stop_qty']:g} шт., "
                         f"остаток {worst['residual_qty']:g} шт., сверх плана {worst['surplus_qty']:g} шт.", summary)
        self.step("Рассчитаны потери и загрузка", main)
        for row in metrics:
            def render(key, row=row):
                return str(row[key]) if row[key] is not None else "нет оценки"
            self.finding(row["machine_code"], f"Загрузка, % — {render('utilization_pct')}. "
                         f"OEE, % — {render('oee_pct')}. MTBF, ч — {render('mtbf_h')}. "
                         f"MTTR, мин — {render('mttr_min')}. MAE, шт. — {render('mae')}. "
                         f"Маржа под риском {row['exposure']:g} ₽, брак {row['scrap_cost']:g} ₽.", main)
        self.lines.append("OEE оценён по паспортному темпу. В MTBF и MTTR условным отказом считается "
                          "остановка подачи. MAE — ошибка прогноза за два часа до конца смены.")
        self.lines.append(f"Допущения по марже {prices['margin']:g} ₽/шт. и браку {prices['scrap']:g} ₽/шт. "
                          "Оценки могут пересекаться. Причинность не установлена.")
        patterns = recurring(hours, ledger)
        repeats = self.add("audit_patterns", "Повторяющиеся потери по часам", patterns,
                           "Группировка по станку, часу, типу смены, изделию, режиму и часовому плану. "
                           "Из пяти или более наблюдений минимум 40% и не менее трёх с дефицитом от 10%. "
                           "Часовые потери могут компенсироваться в пределах смены.")
        if repeats:
            first = patterns[0]
            self.finding("Повторяющееся отставание", f"{first['machine_code']} с {first['hour']} в "
                         f"{first['repeats']} из {first['shift_count']} случаев. {first['next_step']}. "
                         "Учитывайте компенсацию выпуска в другие часы.", repeats)
        spc, ideas = signals(records)
        for idea in ideas:
            idea["exposure"] = round(idea["loss_qty"]*prices["margin"], 2)
        trend = self.add("audit_spc", "Контрольная карта брака", spc,
                         "p-карта ±3σ. База из 5–20 предыдущих сопоставимых смен. Сигнал требует проверки.")
        self.add("audit_pareto", "Парето брака", pareto(hours, "defect_reason", "defect_qty"),
                 "По всем зарегистрированным строкам, включая известные часы неполных смен.")
        self.add("audit_abc", "ABC по объёму заказов", pareto(orders or [], "product_code", "ordered_qty"),
                 "По объёму активных заказов. Границы накопленной доли 80% и 95%.")
        self.add("demo_commitments", "Активные заказы", orders)
        opportunities = self.add("audit_ideas", "Резервы выпуска", ideas,
                                 "Цель — медиана трёх лучших полных смен того же станка, продукта, режима, "
                                 "длительности, типа и плана, не выше плана. Не менее четырёх наблюдений. "
                                 "Сумма отставаний от цели без зачёта превышений. Эффект условный.")
        if opportunities:
            actions = program(ideas, prices["margin"], cost, recovery, budget)
            plan = self.add("audit_program", "Программа улучшений", actions,
                            f"Бюджет {budget:g} ₽. На каждую отдельную группу смен одна мера по {cost:g} ₽. "
                            f"Предполагаем возврат {recovery:g}% резерва без ограничений спроса. "
                            "Окупаемость в периодах той же длины при повторении эффекта. "
                            "Включаем положительный эффект по убыванию в пределах бюджета.")
            selected = [a for a in actions if a["selected"]]
            self.finding("Условная программа", f"При возврате {recovery:g}% резерва и цене меры {cost:g} ₽ "
                         f"в бюджет {budget:g} ₽ входят {len(selected)} мер. "
                         f"Потенциал за вычетом затрат {sum(a['profit_delta'] for a in selected):g} ₽. "
                         "Нужны подтверждение спроса и контроль после внедрения.", plan)
            best = ideas[0]
            self.finding("Первый резерв", f"{best['machine_code']} · {best['shift_name']}. "
                         f"В {best['repeats']} из {best['shift_count']} сопоставимых смен отставание от "
                         f"ориентира {best['target_qty']:g} шт. В сумме {best['loss_qty']:g} шт. "
                         f"{best['next_step']}.", opportunities)
        if trend:
            self.finding("Контроль качества", f"Выходов за пределы p-карты "
                         f"{sum(x['outcome'] == 'Проверить' for x in spc)} из {len(spc)}.", trend)
        elif re.search("spc|контрольн", text):
            self.notes.append("Не хватает пяти сопоставимых смен для базы p-карты.")
        if re.search(r"(?:прогноз\w*|риск) (?:отказ|полом)", text):
            times = {h["machine_code"]: h["end_time"] for h in hours}
            try:
                risks, raw = condition_risk(self.ds.database, list(times), times)
            except ToolError:
                risks, raw = [], []
            risk = self.add("audit_risk", "Риск отказа в следующую смену", risks,
                            "Отдельный синтетический архив состояния. Две учебные группы по сочетанию вибрации "
                            "от 4,5 мм/с и минимум двух сигналов. Доля отказов для той же группы и станка. "
                            "95% интервал Уилсона, минимум 30 закрытых наблюдений. "
                            "Границы и вероятности неприменимы к реальному оборудованию.")
            self.add("condition_history", "Учебный архив состояния до среза", raw)
            if len(risks) < len(times):
                self.notes.append("Для части оборудования недостаточно наблюдений за состоянием узлов.")
            if risk:
                self.finding("Учебный риск следующей смены", " ".join(
                    f"{r['machine_code']} — {r['risk_pct']}% ({r['failure_count']} из {r['shift_count']} "
                    f"наблюдений, интервал {r['lower_pct']}–{r['upper_pct']}%)." for r in risks)
                    + " Отдельная симуляция. Сверьте измерения и осмотры.", risk)
                self.step("Сверены даты наблюдений состояния", risk)
        self.step("Проанализированы повторы и резервы", opportunities or trend or summary)
        try:
            self.investigate(worst)
        except ToolError:
            self.notes.append("Минутные сигналы недоступны. Сохранён почасовой баланс.")
            self.step("Минутные сигналы недоступны", status="incomplete")
        try:
            self.repairs([r["machine_code"] for r in metrics], end)
        except ToolError:
            self.notes.append("Архив ремонтов недоступен.")
        try:
            self.deeper(text, metrics, full, worst)
        except ToolError:
            self.notes.append("Дополнительная проверка не завершена. Сохранены доступные результаты.")
            self.step("Часть проверок недоступна", status="incomplete")
        hypotheses = [
            ("Оборудование", worst["stop_qty"], "Сопоставить время остановки и нулевых циклов"),
            ("Качество", worst["quality_qty"], "Сверить годные и брак с журналом ОТК"),
            ("Подача и режим", worst["residual_qty"], worst["next_step"]),
            ("Персонал", None, "Запросить табель и распределение операций"),
            ("Измерение", None, "Сопоставить счётчик датчика и циклы ПЛК"),
        ]
        self.add("audit_why", "Пять вопросов о причинах", [
            dict(rank=1, question="Что потеряли?", outcome=f"Разрыв с планом {worst['gap_qty']} шт."),
            dict(rank=2, question="Объясняет ли это остановка?", outcome=worst["outcome"]),
            dict(rank=3, question="Когда потери были наибольшими?", outcome=worst["next_step"]),
            dict(rank=4, question="Были ли блокировки повторного пуска?", outcome="Нужны команды пуска и блокировки"),
            dict(rank=5, question="Возникал ли повтор после мер?", outcome="Сверить журнал мер и контроль"),
        ], "Проверяемые вопросы. Без журналов нельзя установить первопричину.")
        self.add("audit_causes", "Ветви причин худшей смены",
                 [dict(category=k, loss_qty=v, next_step=action) for k, v, action in hypotheses],
                 "Гипотезы для проверки. Остаток не приписывается конкретной причине.")
        valid = all(abs(r["gap_qty"] - r["quality_qty"] - r["stop_qty"] - r["residual_qty"]
                        + r["surplus_qty"]) < .005 for r in full if r["stop_qty"] is not None)
        if not valid or total(full, "actual_qty") != total(metrics, "actual_qty"):
            raise ToolError("Не сошёлся баланс потерь. Публикация итогов остановлена.")
        if re.search(r"узк\w+ мест", text):
            self.notes.append("Для подтверждения узкого места нужны маршруты изделий и очереди между операциями.")
        if re.search("персонал|сотрудник|табел", text):
            self.notes.append("Для проверки персонала прикрепите Excel с табелем по сменам.")
        self.step("Итоги по станкам и баланс известных интервалов сверены", summary)


def research(text, dataset, session, context):
    previous = session.study if session.study.get("analysis") == "audit" and FOLLOW.fullmatch(text) else {}
    boundary_follow = (session.study.get("analysis") == "thresholds"
                       and not any(regex.search(text) for regex in (SCHEDULE, AUDIT, IMPORT))
                       and re.search(r"темп|шт/ч|без склад|без резерв|задержк|ждать|через \d+ мин", text))
    if not (boundary_follow or AUDIT.search(text) or LIMITS.search(text) or SCHEDULE.search(text)
            or previous or IMPORT.search(text)):
        return None
    work = Research(dataset, session, context)
    session.progress = []
    try:
        if IMPORT.search(text):
            from ..imports import analyze_import
            analyze_import(work)
        elif LIMITS.search(text) or boundary_follow:
            call = order_call(text + " сравни склад и резерв", session)
            if isinstance(call, str) or not call:
                raise ValueError(call or "Уточните станок, дату и время прогноза.")
            work.boundary(call.arguments)
        else:
            if SCHEDULE.search(text):
                session.study = {}
            work.run(text, previous)
    except (ValueError, ToolError) as exc:
        return QueryResponse(status="no_data" if isinstance(exc, ToolError) else "clarification",
                             text=str(exc), facts=(), notes=(), table_ids=(), source_ids=(), trace=tuple(work.steps),
                             engine="demo", dataset=session.dataset)
    session.previous = work.focus
    session.dialogue = work.period
    session.checkpoint = session.production_report = None
    session.study = work.settings
    return work.response()
