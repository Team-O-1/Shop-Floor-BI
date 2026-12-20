export type Engine = 'demo' | 'ollama' | 'gigachat'
export type Dataset = 'overlap' | 'late' | 'missing'
type Origin = 'synthetic_demo' | 'uploaded' | 'personal'
export interface HealthResponse {
  status: 'ok'
  engine: Engine
  data_origin: Origin
  dataset_version: number
  timezone: string
}
export interface DatasetResponse { id: Dataset; label: string; shift_date: string }
export interface SessionResponse { session_token: string; dataset: Dataset }
export interface Shift { machine_code: string; shift_date: string; shift_type: 'day' | 'night' }
export interface Assumptions {
  good_units_per_hour: number | null
  downstream_capacity_qty: number | null
  remaining_demand_qty: number | null
  margin_per_unit: number | null
  implementation_cost: number | null
}
export interface Scenario extends Assumptions { recovery_minutes: number }
export type InvestigationInput = Shift & Partial<Scenario>
export type Row = Record<string, unknown>
export interface StoredResultTable {
  result_id: string
  columns: string[]
  rows: Row[]
  period: string
  source_tool: string
  metadata: Row
}
export interface SourceResponse {
  doc_id: string
  chunk_id: string
  source: string
  title: string
  section_title: string
  content: string
  metadata: {
    machine_code: string | null
    line_code: string | null
    workshop_name: string | null
    shift_name: string | null
    doc_type: 'incidents_log' | 'equipment_manuals' | 'shop_floor_playbooks'
    timestamp: string
  }
  relation: 'current_event' | 'historical_analogue' | 'reference'
  data_origin: Origin
}
export interface Fact {
  fact_id: string
  label: string
  value: string | number | boolean | null
  unit: string
  source_ids: string[]
}
export interface TraceEvent {
  tool: string
  arguments: Row
  status: string
  result_id: string | null
}
export interface QueryResponse {
  publication?: Publication | null
  status: 'ok' | 'clarification' | 'partial' | 'no_data' | 'error'
  text: string
  facts: Fact[]
  trace: TraceEvent[]
  source_ids: string[]
  table_ids: string[]
  notes: string[]
  engine: Engine
  answer_source?: 'model' | 'tool' | null
  dataset: Dataset
  data_origin: Origin
}
export type CalculationName = 'get_production_metrics' | 'calculate_table' | 'compare_periods'
  | 'run_what_if_scenario' | 'query_production_metrics'
export interface ToolResult {
  publication?: Publication | null
  result_id: string
  status: 'ok' | 'no_data' | 'incomplete' | 'failed' | 'forbidden'
  kind: 'query' | 'diagnosis' | 'scenario' | 'knowledge'
  facts: Fact[]
  period: string
  notes: string[]
}
export interface Report {
  response: QueryResponse
  tables: StoredResultTable[]
  sources: SourceResponse[]
  warnings: string[]
  title: string
  kind: 'query' | 'investigations' | 'calculations'
  shift?: Shift
  calculation?: CalculationName
}

export type ExportFormat = 'xlsx' | 'docx' | 'pdf' | 'pptx'
export interface ChartView {
  title: string
  unit: string
  series: string[]
  keys: string[]
  result_id: string
  points: { label: string; values: (number | null)[]; row: number }[]
}
export interface Publication {
  id: string
  title: string
  expanded: boolean
  checks?: string[]
  formats: ExportFormat[]
  charts: ChartView[]
}
