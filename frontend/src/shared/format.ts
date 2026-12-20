import type { Row } from './types'

const tools: Record<string, string> = {
  audit_risk: 'Риск отказа', condition_history: 'Архив состояния',
  audit_program: 'Программа улучшений', audit_why: 'Пять вопросов о причинах',
  audit_patterns: 'Повторяющиеся потери по часам', audit: 'Аудит производства', audit_shifts: 'Покрытие и смены', audit_ledger: 'Баланс по часам',
  audit_hours: 'Исходный выпуск', audit_spc: 'Контрольная карта', audit_ideas: 'Возможности улучшения',
  audit_repairs: 'Проверка ремонтов', audit_effects: 'Изменение темпа', audit_causes: 'Гипотезы',
  audit_pareto: 'Парето брака', audit_abc: 'ABC по заказам', thresholds: 'Границы решения',
  schedule_plans: 'Варианты расписания', schedule_jobs: 'График партий', schedule_inputs: 'Нормативы',
  import_summary: 'Сверка файлов', import_file: 'Строки импорта', journal: 'Журнал решений',
  choices_now: 'Затраты при немедленном решении',
  orders: 'Заказы под риском', choices: 'Стоимость вариантов', deadline: 'Цена ожидания',
  order_allocation: 'Распределение по заказам', demo_commitments: 'Сроки и ставки по заказам',
  demo_support: 'Окна, запасы и допуски ресурсов',
  forecast_inputs: 'План и факт на момент прогноза', shift_ledger: 'Сверка по часам',
  action_history: 'История мер и выпуска', incident_log: 'События выбранной смены',
  shift_archive: 'Архив смен', analyze_production: 'Анализ производства', demo_runs: 'Архив заказов и ремонтов',
  repair_hours: 'Почасовой факт до и после ремонта',
  demo_signals: 'Поминутные сигналы', scenario_inputs: 'Параметры окупаемости',
  reconcile_losses: 'Баланс потерь по часам',
  get_shift_hours: 'Выпуск по часам',
  get_downtime_events: 'Журнал простоев',
  get_window_quality: 'Качество в окне',
  diagnose_anomalies: 'Проверка гипотезы',
  run_what_if_scenario: 'Сценарий восстановления',
  compare_periods: 'Сравнение периодов',
  calculate_table: 'Расчёт по таблице',
  get_production_metrics: 'Показатели производства',
  shopfloor_metrics: 'Производственные показатели',
  demo_machine_states: 'Журнал состояний станков',
  downtime_events: 'Записи журнала простоев',
  query_production_metrics: 'Запрос SQL',
  investigate_shift: 'Расследование смены',
  investigate_and_simulate: 'Расследование и сценарий',
  search_docs: 'Поиск документов',
}
const columns: Record<string, string> = {
  recovery_pct: 'Возврат, %', selected: 'В бюджете', question: 'Вопрос', investment: 'Стоимость меры, ₽',
  payback_periods: 'Периодов окупаемости', budget_left: 'Остаток бюджета, ₽',
  risk_pct: 'Риск отказа, %', assessed_at: 'Срез, МСК', vibration: 'Вибрация, мм/с', alarm_count: 'Сигналов',
  observed_until: 'Проверено до', failed_next_shift: 'Отказ в смене',
  median_gap: 'Медиана потерь, шт.', stop_matches: 'Совпадений с простоем',
  oee_pct: 'OEE, %', availability_pct: 'Доступность, %', performance_pct: 'Производительность, %',
  quality_pct: 'Качество, %', failure_count: 'Условных отказов', mtbf_h: 'MTBF, ч', mttr_min: 'MTTR, мин',
  mae: 'Ошибка, шт.', forecast_count: 'Прогнозов', scrap_cost: 'Брак, ₽', setup_cost: 'Наладка, ₽',
  stop_cost: 'Простой, ₽', target_qty: 'Ориентир, шт.', lower_pct: 'Нижняя, %', upper_pct: 'Верхняя, %',
  baseline_pct: 'Среднее, %', cumulative_pct: 'Накоплено, %', abc: 'Группа ABC', profile: 'Изделия и режим',
  repeats: 'Повторов', lower: 'От', upper: 'До', cost_at_lower: 'Затраты в начале диапазона, ₽',
  cost_at_upper: 'Затраты в конце диапазона, ₽', batches: 'Партий', file_row: 'Строка файла', file_count: 'Файлов',
  file_number: 'Номер файла', staff: 'Сотрудники', material: 'Материал, шт.', repair_cost: 'Ремонт, ₽',
  order_code: 'Заказ', due_at: 'Срок, МСК', ordered_qty: 'Заказано, шт.', on_time: 'В срок, шт.',
  late_qty: 'С опозданием, шт.', unfinished: 'Осталось к концу смены, шт.', penalty: 'Штраф, ₽',
  penalty_rate: 'Ставка, ₽/шт.', main_qty: 'Основной выпуск к сроку, шт.',
  extra_qty: 'Дополнительно к сроку, шт.', prior_qty: 'Предыдущие заказы, шт.',
  late_min: 'Мин. опоздает, шт.', late_max: 'Макс. опоздает, шт.', penalty_min: 'Мин. штраф, ₽',
  penalty_max: 'Макс. штраф, ₽', due_min: 'До срока, мин', total_cost: 'Затраты со штрафами, ₽',
  activation_cost: 'Разовые затраты, ₽', stock_qty: 'Со склада, шт.', reserve_qty: 'Задание резерву, шт.',
  stock_at: 'Доставка, МСК', reserve_at: 'Пуск после наладки, МСК', reserve_end: 'Остановка резерва, МСК',
  decide_at: 'Решение, МСК', delay_min: 'Ожидание, мин', min_late: 'Мин. опоздает, шт.',
  service_plan: 'Вариант с минимумом опозданий', service_cost: 'Его стоимость, ₽',
  wait_cost: 'Цена ожидания, ₽', resource: 'Ресурс', available_at: 'Доступен с, МСК',
  available_until: 'Доступен до, МСК', lead_min: 'Подготовка, мин', supply_limit: 'Лимит, шт.',
  rate_per_hour: 'Темп ресурса, шт/ч', clearance: 'Допуск',
  scenario: 'Сценарий', pace: 'Темп, шт/ч', projected_qty: 'К концу смены, шт', known_qty: 'Учтено, шт',
  hours_left: 'Осталось часов', category: 'Статья', exposure: 'Оценка, ₽', loss_qty: 'Потери, шт',
  peak_window: 'Пиковый час', next_step: 'Проверка', case_id: 'Случай', outcome: 'Результат',
  early_gain: 'Смены 1–3, шт/ч', late_gain: 'Смены 8–10, шт/ч', position: 'Смена относительно меры',
  symptom: 'Признак', period: 'Смена', machine: 'Станок', product: 'Изделие', mode: 'Режим', good: 'Годные, шт',
  received: 'Получено часов', id: 'ID отчёта',
  state: 'Состояние', feed_ready: 'Подача', speed_pct: 'Скорость, %', plc_cycles: 'Циклы ПЛК',
  sensor_cycles: 'Циклы датчика', shift_date: 'Дата смены', hours: 'Часы', run_id: 'ID записи',
  actual_rate: 'Факт, шт/ч', standard_rate: 'Состав 50/50, шт/ч', mix_rate: 'Вклад состава, шт/ч',
  action_id: 'Ремонт', applied_at: 'Выполнен', action_description: 'Действие', good_qty: 'Годные, шт',
  repaired_rate: 'После ремонта, шт/ч', control_rate: 'Контрольный станок, шт/ч', effect_rate: 'Эффект, шт/ч',
  base_a: 'База ремонтируемого станка, шт/ч', base_b: 'База контрольного станка, шт/ч',
  planned_state: 'Плановое состояние',
  stop_only_qty: 'Только простой без учёта брака, шт',
  gap_qty: 'План − годные, шт', quality_qty: 'Брак в дефиците, шт', stop_qty: 'Оценка простоя, шт',
  residual_qty: 'Остаток, шт', surplus_qty: 'Перевыпуск, шт', stopped_min: 'Остановка, мин', event_ids: 'События',
  product_code: 'Изделие', operating_mode: 'Режим', max_capacity_per_hour: 'Паспортная мощность, шт/ч',
  start_time: 'Начало смены', end_time: 'Конец смены', capacity_conflict: 'Противоречие с мощностью',
  starts_at: 'Начало часа', ends_at: 'Конец часа', planned_qty: 'План, шт', actual_qty: 'Годный выпуск, шт',
  defect_qty: 'Брак, шт', production_id: 'ID записи', machine_code: 'Станок', shift_name: 'Смена',
  event_id: 'Событие', started_at: 'Начало', ended_at: 'Конец', duration_min: 'Длительность, мин',
  reason: 'Причина', incident_notes: 'Примечание', shift_type: 'Тип смены', workshop_name: 'Цех',
  line_code: 'Линия', inspection_doc_id: 'Осмотр', defect_rate_pct: 'Доля брака, %',
  outside_defect_rate_pct: 'Брак вне окна, %', hours_received: 'Получено часов', hours_expected: 'Ожидалось часов',
  plan_deviation_pct: 'Отклонение, %', finding: 'Вывод', loss_window: 'Окно недовыпуска',
  overlap_min: 'Пересечение, мин', inspection: 'Запись осмотра', requested_minutes: 'Запрошено, мин',
  available_minutes: 'Подтверждено, мин', recovered_minutes: 'Учтено, мин', good_units_per_hour: 'Выпуск, шт/ч',
  downstream_capacity_qty: 'Мощность участка, шт', remaining_demand_qty: 'Спрос, шт',
  margin_per_unit: 'Маржа, ₽/шт', implementation_cost: 'Затраты, ₽', potential_qty: 'Потенциал, шт',
  shipped_qty: 'Доп. отгрузка, шт', limiting_factor: 'Ограничение', profit_delta: 'Изменение прибыли, ₽',
  break_even_qty: 'Безубыточность, шт', metric: 'Показатель', baseline: 'База', current: 'Текущее',
  delta: 'Разница', delta_unit: 'Ед. разницы', relative_change_pct: 'Изменение, %', numerator: 'Числитель',
  denominator: 'Знаменатель', share: 'Доля, %', ratio: 'Отношение', row_count: 'Строк', record_count: 'Записей',
  order_status: 'Статус заказа', defect_reason: 'Причина брака', recorded_at: 'Время записи',
  rank: 'Место', inspected_qty: 'Годные + брак, шт.', shift_count: 'Смен',
  utilization_pct: 'Загрузка, %', state_coverage_pct: 'Покрытие состояний, %',
  scheduled_min: 'По графику, мин', running_min: 'В работе, мин', setup_min: 'Переналадка, мин',
  idle_min: 'Ожидание, мин', downtime_min: 'Простой по журналу, машино-мин',
  previous_week: 'Предыдущая неделя', current_week: 'Последняя полная неделя',
  previous_good: 'Годные, предыдущая неделя, шт.', current_good: 'Годные, последняя неделя, шт.',
  good_delta: 'Изменение выпуска, шт.', previous_defect_pct: 'Брак, предыдущая неделя, %',
  current_defect_pct: 'Брак, последняя неделя, %', defect_delta_pp: 'Изменение доли брака, п. п.',
  active_order_count: 'Активных заказов', active_order_qty: 'Объём активных заказов, шт.',
}
export const toolName = (code: string) => Object.hasOwn(tools, code) ? tools[code] : code
export const columnName = (code: string) => Object.hasOwn(columns, code) ? columns[code] : code

const numberFormat = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 12 })
const dateFormat = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Moscow' })
const timeFormat = new Intl.DateTimeFormat('ru-RU', {
  timeZone: 'Europe/Moscow', hour: '2-digit', minute: '2-digit',
})

function moscowDate(iso: string) {
  return new Date(/^\d{4}-\d{2}-\d{2}[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?$/.test(iso)
    ? iso.replace(' ', 'T') + '+03:00' : iso)
}
export function dateText(iso: string) {
  const date = moscowDate(iso)
  return Number.isNaN(date.getTime()) ? iso : dateFormat.format(date)
}
export function timeText(iso: string) {
  const date = moscowDate(iso)
  return Number.isNaN(date.getTime()) ? iso : timeFormat.format(date)
}
export function localDates(text: string) {
  return text.replace(/\b\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?/g,
    iso => iso.includes('T') ? dateText(iso) + ' ' + timeText(iso) : dateText(iso))
}
export function periodText(text: string) {
  return localDates(text).replace(/(\d{2}\.\d{2}\.\d{4}) (День|Ночь)(?!\p{L})/gu, '$1 / $2')
}
export function shiftColumn(rows: Row[], shownPeriod?: string, hasTypeColumn = false) {
  const parsed = rows.map(row => /^(\d{4}-\d{2}-\d{2}) (День|Ночь)$/.exec(String(row.shift_name)))
  if (parsed.length && parsed.every(shift => shift !== null)) {
    const repeated = parsed.every(([name, , type], i) => name === shownPeriod ||
      (hasTypeColumn && rows[i].shift_type === (type === 'День' ? 'day' : 'night')))
    const type = parsed[0][2]
    if (repeated || parsed.every(shift => shift[2] === type)) {
      const heading = repeated ? 'Дата смены' : type === 'День' ? 'Дневная смена' : 'Ночная смена'
      return { heading, cells: parsed.map(shift => dateText(shift[1])) }
    }
  }
  return { heading: 'Смена', cells: rows.map(row =>
    typeof row.shift_name === 'string' ? periodText(row.shift_name) : valueText(row.shift_name)) }
}
export function valueText(value: unknown): string {
  if (value == null || value === '') return '—'
  if (typeof value === 'number') {
    return numberFormat.format(value).replace(/^(\d)(\d{3})(?=,|$)/, '$1\u00a0$2').replace(/^-/, '−')
  }
  if (typeof value === 'boolean') return value ? 'Да' : 'Нет'
  if (typeof value === 'object') return JSON.stringify(value)
  const text = String(value)
  if (/^\d{4}-\d\d-\d\dT\d\d:\d\d/.test(text)) return dateText(text) + ' ' + timeText(text)
  return text.replace(/\b\d{4}-\d\d-\d\d\b/g, dateText)
}
export function signed(value: number) {
  return (value > 0 ? '+' : '') + valueText(value)
}

export const reportLayouts = [
  { value: 'daily', label: 'Итоги производства' },
  { value: 'summary', label: 'Для директора' },
  { value: 'engineering', label: 'Расследование' },
  { value: 'quality', label: 'Для ОТК' },
  { value: 'equipment', label: 'Для механика' },
  { value: 'finance', label: 'Экономика' },
  { value: 'meeting', label: 'Протокол планёрки' },
]
