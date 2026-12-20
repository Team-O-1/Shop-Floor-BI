import { calculationResponse, documentIds, readShift } from '../shared/model.ts'
import { toolName } from '../shared/format.ts'
import { equipmentFromRows, queryDates } from '../shared/scope.ts'
import type {
  CalculationName, Dataset, DatasetResponse, Engine, ExportFormat, HealthResponse, InvestigationInput, QueryResponse,
  Report, Row, SessionResponse, SourceResponse, StoredResultTable, ToolResult,
} from '../shared/types'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export async function request<T>(path: string, token?: string, body?: unknown): Promise<T> {
  const headers = new Headers()
  if (token) headers.set('X-Session-Token', token)
  if (body) headers.set('Content-Type', 'application/json')
  const response = await fetch(path, {
    method: body ? 'POST' : 'GET', headers, cache: 'no-store', redirect: 'error',
    body: body ? JSON.stringify(body) : undefined,
  })
  if (response.ok) return response.json()
  const detail = (await response.json().catch(() => ({})))?.detail
  const message: Record<number, string> = {
    401: 'Срок действия сессии истёк.',
    404: 'Данные не найдены в текущей сессии.',
    409: 'Для SQL-запроса нужен сервер с подключённой языковой моделью.',
    422: 'Проверьте значения и диапазоны параметров.',
    502: 'Сервер аналитики недоступен. Повторите попытку позже.',
    503: 'Достигнут лимит активных демосессий. Повторите попытку позже.',
    504: 'Сервер не успел ответить. Повторите запрос.',
  }
  throw new ApiError(response.status, typeof detail === 'string' && response.status === 422
    ? detail : message[response.status] ?? 'Ошибка сервера (' + response.status + '). Повторите запрос.')
}

export function errorText(error: unknown) {
  if (error instanceof ApiError) return error.message
  if (error instanceof SyntaxError) return 'Не удалось прочитать ответ сервера. Проверьте подключение к API.'
  return 'Соединение с сервером прервано. Проверьте подключение и повторите запрос.'
}

export const bootstrap = () => Promise.all([
  request<HealthResponse>('/health'), request<DatasetResponse[]>('/api/datasets'),
])
function workspaceKey() {
  try {
    const key = 'shopfloor.profile.v1'
    const existing = localStorage.getItem(key)
    if (existing && /^[a-f0-9]{64}$/.test(existing)) return existing
    const id = Array.from(crypto.getRandomValues(new Uint8Array(32)), byte => byte.toString(16).padStart(2, '0')).join('')
    localStorage.setItem(key, id)
    return id
  } catch {
    return undefined
  }
}
export const startSession = (dataset: Dataset) =>
  request<SessionResponse>('/api/sessions', undefined, { dataset, workspace: workspaceKey() })

export async function loadEquipment(session: SessionResponse) {
  const token = session.session_token
  const result = await request<ToolResult>('/api/calculations', token, {
    name: 'get_production_metrics', arguments: { group_by: ['line', 'machine'], limit: 200, include_kpis: false },
  })
  if (result.status !== 'ok' && result.status !== 'incomplete') return equipmentFromRows([])
  const table = await request<StoredResultTable>('/api/tables/' + encodeURIComponent(result.result_id), token)
  return equipmentFromRows(table.rows)
}

export type Action =
  | { kind: 'archive'; id: string; title: string }
  | { kind: 'query'; question: string }
  | { kind: 'investigations'; input: InvestigationInput }
  | { kind: 'calculations'; name: CalculationName; args: Row; title?: string }

async function related<T>(ids: string[], path: 'tables' | 'sources', token: string, warnings: string[]) {
  const results = await Promise.allSettled(ids.map(id => request<T>('/api/' + path + '/' + encodeURIComponent(id), token)))
  const loaded: T[] = []
  results.forEach((result, i) => {
    if (result.status === 'fulfilled') loaded.push(result.value)
    else {
      if (result.reason instanceof ApiError && result.reason.status === 401) throw result.reason
      warnings.push('Не удалось загрузить ' + (path === 'tables' ? 'таблицу ' : 'документ ') + ids[i] + '.')
    }
  })
  return loaded
}

export async function run(
  action: Action, session: SessionResponse, engine: Engine, previous: StoredResultTable[],
): Promise<Report> {
  const token = session.session_token
  const warnings: string[] = []
  let response: QueryResponse
  let title: string
  if (action.kind === 'calculations') {
    const result = await request<ToolResult>('/api/calculations', token, { name: action.name, arguments: action.args })
    response = calculationResponse(result, action.name, action.args, session.dataset, engine)
    title = action.title ?? toolName(action.name)
  } else if (action.kind === 'archive') {
    response = await request<QueryResponse>('/api/watch/reports/' + encodeURIComponent(action.id) + '/open', token, {})
    title = action.title
  } else if (action.kind === 'query') {
    const normalized = engine === 'demo' ? queryDates(action.question) : action.question
    response = await request<QueryResponse>('/api/query', token, {
      question: normalized.length <= 8000 ? normalized : action.question,
    })
    title = action.question
  } else {
    response = await request<QueryResponse>('/api/investigations', token, action.input)
    title = action.input.recovery_minutes != null
      ? 'Сценарий восстановления на ' + action.input.recovery_minutes + ' мин'
      : 'Расследование смены'
  }
  const tables = await related<StoredResultTable>(response.table_ids, 'tables', token, warnings)
  if (action.kind === 'calculations' && Array.isArray(action.args.result_ids)) {
    for (const id of action.args.result_ids) {
      const source = previous.find(t => t.result_id === id)
      if (source && !tables.includes(source)) tables.push(source)
    }
  }
  const ids = documentIds(response, tables)
  const documents = await related<SourceResponse>(ids, 'sources', token, warnings)
  const sources = [...new Map(documents.map(source => [source.chunk_id, source])).values()]
  if (tables.some(table => table.metadata.truncated === true)) warnings.push('Выборка усечена по лимиту строк.')
  const shift = action.kind === 'calculations' ? undefined : readShift(tables) ?? (action.kind === 'investigations' ? {
    machine_code: action.input.machine_code, shift_date: action.input.shift_date, shift_type: action.input.shift_type,
  } : undefined)
  return {
    response, tables, sources, warnings, title, shift, kind: action.kind === 'archive' ? 'query' : action.kind,
    calculation: action.kind === 'calculations' ? action.name : undefined,
  }
}

export async function fetchReport(id: string, format: ExportFormat, chart: number | null, token: string, layout = 'daily', custom = false) {
  const name = encodeURIComponent(id) + '.' + format
  const params = new URLSearchParams()
  if (chart != null) params.set('chart', String(chart))
  if (format !== 'xlsx' && layout !== 'daily') params.set('layout', layout)
  if (format === 'docx' && custom) params.set('custom', 'true')
  const path = chart == null ? '/api/watch/files/' + name : '/api/reports/' + name + '?' + params
  const response = await fetch(path, {
    headers: new Headers({ 'X-Session-Token': token }), cache: 'no-store', redirect: 'error',
  })
  if (!response.ok) throw new ApiError(response.status, [401, 404].includes(response.status)
    ? 'Отчёт недоступен. Повторите запрос в текущей сессии.' : 'Не удалось подготовить отчёт.')
  const blob = await response.blob()
  const kind = format === 'docx' ? 'wordprocessingml.document' : format === 'pptx' ? 'presentationml.presentation' : 'spreadsheetml.sheet'
  if (!blob.size || blob.type !== (format === 'pdf' ? 'application/pdf' : 'application/vnd.openxmlformats-officedocument.' + kind))
    throw new ApiError(502, 'Получен неверный формат отчёта.')
  return blob
}

export function saveFile(blob: Blob, title: string, format: ExportFormat) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = 'Shop Floor BI — ' + title + '.' + format
  const activeContainer = document.querySelector('dialog:modal') ?? document.body
  activeContainer.append(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 30000)
}
