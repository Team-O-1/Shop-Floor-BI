import type {
  CalculationName, Dataset, Engine, Fact, QueryResponse, Row, Scenario, Shift, StoredResultTable, ToolResult,
} from './types'

export const defaultShift: Shift = { machine_code: 'S-102', shift_date: '2026-12-11', shift_type: 'day' }
export const defaultScenario: Scenario = {
  recovery_minutes: 60,
  good_units_per_hour: 60,
  downstream_capacity_qty: 50,
  remaining_demand_qty: 40,
  margin_per_unit: 150,
  implementation_cost: 5000,
}
export const engines: Record<Engine, string> = { demo: 'Демо', gigachat: 'GigaChat', ollama: 'Ollama' }

export function latest(tables: StoredResultTable[], tool: string) {
  return [...tables].reverse().find(table => table.source_tool === tool)
}

export function readShift(tables: StoredResultTable[]): Shift | undefined {
  const table = latest(tables, 'get_shift_hours') ?? latest(tables, 'get_downtime_events')
  const machine = table?.rows[0]?.machine_code
  const date = table?.period.match(/^(\d{4}-\d\d-\d\d) (День|Ночь)$/)
  if (!date || typeof machine !== 'string') return
  return { machine_code: machine, shift_date: date[1], shift_type: date[2] === 'Ночь' ? 'night' : 'day' }
}

export function isTableRef(id: string) {
  return /^(?:audit|analyze_production|study_source|reconcile_losses|get_shift_hours|get_downtime_events|get_window_quality|diagnose_anomalies|run_what_if_scenario|compare_periods|calculate_table|get_production_metrics|query_production_metrics|investigate_shift|investigate_and_simulate|search_docs)_[a-f\d]+$/i.test(id)
}
export function isDatabaseRef(id: string) {
  return /^(?:production_metrics|downtime_events|shifts|machines|lines|workshops|unit_economics|capacity_and_demand|semantic_layer|open_incidents)(?:$|:)/.test(id)
}

export function documentIds(response: QueryResponse, tables: StoredResultTable[]) {
  const exclude = new Set([...response.table_ids, ...response.trace.map(event => event.result_id)])
  const ids = new Set(response.source_ids.filter(id => !exclude.has(id) && !isTableRef(id) && !isDatabaseRef(id)))
  for (const table of tables) {
    if (table.source_tool !== 'get_downtime_events') continue
    for (const row of table.rows) {
      if (typeof row.inspection_doc_id === 'string' && row.inspection_doc_id) ids.add(row.inspection_doc_id)
      if (row.machine_code !== 'S-102' || response.data_origin !== 'synthetic_demo') continue
      const context = ['INC-2026-001', 'INC-2026-002', 'MAN-S102', 'PB-DOWNTIME-001']
      if (response.dataset === 'late') context.push('PB-DEFECT-001')
      for (const doc of context) {
        if (![...ids].some(id => id === doc || id.startsWith(doc + '::'))) ids.add(doc + '::sec02::01')
      }
    }
  }
  return [...ids]
}

export function factTable(fact: Fact, tables: StoredResultTable[]) {
  return tables.find(table => fact.fact_id.startsWith(table.result_id + ':'))
}

export function calculationResponse(
  result: ToolResult, name: CalculationName, args: Row, dataset: Dataset, engine: Engine,
): QueryResponse {
  const status = { ok: 'ok', no_data: 'no_data', incomplete: 'partial', failed: 'error', forbidden: 'error' } as const
  const title = {
    ok: 'Расчёт выполнен.', no_data: 'Нет данных за выбранный период.',
    incomplete: 'Расчёт выполнен по неполным данным.', failed: 'Не удалось выполнить расчёт.',
    forbidden: 'Недостаточно прав для этого расчёта.',
  }
  return {
    publication: result.publication,
    status: status[result.status], text: title[result.status], notes: result.notes, facts: result.facts,
    source_ids: [...new Set(result.facts.flatMap(fact => fact.source_ids))],
    table_ids: ['ok', 'incomplete'].includes(result.status) ? [result.result_id] : [],
    trace: [{ tool: name, arguments: args, status: result.status, result_id: result.result_id }],
    engine: name === 'query_production_metrics' ? engine : 'demo', dataset, data_origin: 'synthetic_demo',
  }
}

export function minutesOfDay(time: string) {
  const [hour, minute] = time.split(':').map(Number)
  return hour * 60 + minute
}

export function hourlyLoss(window: string | undefined, start: string, row: Row) {
  if (!window || row.actual_qty == null || row.planned_qty == null) return 0
  const [from, to] = window.split('–').map(minutesOfDay)
  const hour = minutesOfDay(start)
  const inside = from > to ? hour >= from || hour < to : hour >= from && hour < to
  const gap = Number(row.planned_qty) - Number(row.actual_qty)
  return inside && gap > 0 ? gap : 0
}

export function rangeOnAxis(start: string, end: string, origin: string, span: number) {
  const base = minutesOfDay(origin)
  const relative = (time: string) => {
    const delta = minutesOfDay(time) - base
    return delta < 0 && delta + 1440 <= span ? delta + 1440 : delta
  }
  const clip = (minute: number) => Math.min(100, Math.max(0, minute * 100 / span))
  const left = clip(relative(start))
  const width = clip(relative(end)) - left
  if (!(width > 0)) return
  return { left: left + '%', width: width + '%' }
}

export function barScale(points: {values: (number | null)[]}[], maximum = 0) {
  const values = points.flatMap(p => p.values).filter(v => v != null)
  const min = Math.min(0, ...values)
  const span = Math.max(maximum, ...values) - min || 1
  const zero = 100 * Math.abs(min) / span
  return { zero, bar(value: number) {
    return { left: 100 * (Math.min(0, value) - min) / span + '%', width: 100 * Math.abs(value) / span + '%' }
  } }
}
