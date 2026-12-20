import { SelectField } from '../../shared/ui/SelectField'
import {
  AlertTriangle, ArrowUpRight, BookOpen, CheckCircle2, FileCheck2,
  History, Info, Table2,
} from 'lucide-react'
import { columnName, dateText, shiftColumn, timeText, toolName, valueText } from '../../shared/format'
import type { QueryResponse, SourceResponse, StoredResultTable } from '../../shared/types'
import './evidence.css'

export type EvidenceTarget = {
  kind: 'tables' | 'sources' | 'trace'
  id?: string
  at?: string
  caseId?: string
  machine?: string
  shiftName?: string
  scenario?: string
  order?: string
  row?: number
  interval?: { start: string; end: string }
}

type EvidenceProps = {
  response: QueryResponse
  tables: StoredResultTable[]
  sources: SourceResponse[]
  target: EvidenceTarget
  onOpen: (to: EvidenceTarget) => void
}

const relations = {
  current_event: { order: 0, label: 'Текущее событие', Icon: FileCheck2 },
  historical_analogue: { order: 1, label: 'Исторический аналог', Icon: History },
  reference: { order: 2, label: 'Норматив / справочник', Icon: BookOpen },
}

const documentTypes = {
  incidents_log: 'Журнал инцидентов и осмотров',
  equipment_manuals: 'Руководство по оборудованию',
  shop_floor_playbooks: 'Производственный регламент',
}

const statuses: Record<string, string> = {
  ok: 'Выполнено', incomplete: 'Неполные данные', no_data: 'Нет данных',
  failed: 'Ошибка', forbidden: 'Доступ ограничен', clarification: 'Уточнение',
}

function localDates(text: string) {
  return text.replace(/\b\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?/g,
    iso => iso.includes('T') ? `${dateText(iso)} ${timeText(iso)}` : dateText(iso))
}

function cellText(column: string, value: unknown) {
  if (value == null) {
    if (column === 'actual_qty') return 'Нет данных'
    if (column.endsWith('_pct') || ['ratio', 'share', 'profit_delta', 'break_even_qty'].includes(column)) {
      return 'Не рассчитано'
    }
    return '—'
  }
  if (typeof value === 'string') {
    if (column === 'shift_type') return value === 'day' ? 'Дневная' : value === 'night' ? 'Ночная' : value
    if (column === 'order_status' && value === 'active') return 'Активен'
    if (column === 'state' || column === 'planned_state') {
      const equipment: Record<string, string> = {
        running: 'В работе', setup: 'Переналадка', stopped: 'Остановка', idle: 'Ожидание',
      }
      if (Object.hasOwn(equipment, value)) return equipment[value]
    }
    if (column === 'metric') return columnName(value)
  }
  return valueText(value)
}

function matchesEvent(table: StoredResultTable, id: string) {
  return table.source_tool === 'get_downtime_events' &&
    table.rows.some(row => `downtime_events:${row.event_id}` === id)
}

function tableLabel(table: StoredResultTable) {
  const name = typeof table.metadata.title === 'string' ? table.metadata.title : toolName(table.source_tool)
  const period = table.period ? `, ${localDates(table.period)}` : ''
  const quality = table.source_tool === 'diagnose_anomalies' && table.columns.includes('defect_rate_pct')
  return name + (quality ? ' с проверкой брака' : '') + period
}

export function TableData({ table, tables, sources, target, onOpen }: EvidenceProps & { table: StoredResultTable }) {
  const { columns, rows, source_tool: tool } = table
  if (!rows.length) return <p className="ev-empty">В таблице нет строк.</p>

  function cell(row: Record<string, unknown>, column: string) {
    const value = row[column]
    const text = cellText(column, value)
    const event = `downtime_events:${row.event_id}`
    if (column === 'shift_name' && typeof value === 'string' && typeof row.machine_code === 'string' && tool.startsWith('audit')) {
      const hourly = tables.find(t => t.source_tool === (tool === 'audit_ledger' ? 'audit_hours' : 'audit_ledger'))
      if (hourly && tool !== 'audit_hours') return <button type="button" className="ev-link"
        onClick={() => onOpen({kind:'tables', id:hourly.result_id, machine:String(row.machine_code), shiftName:value})}>
        {text} <ArrowUpRight size={14}/></button>
    }
    if (column === 'inspection_doc_id') {
      const source = sources.find(item => item.doc_id === value || item.source === event)
      if (source) {
        return <button type="button" className="ev-link" title={source.title}
          onClick={() => onOpen({ kind: 'sources', id: source.chunk_id })}>
          {source.doc_id} <ArrowUpRight size={15} />
        </button>
      }
    }
    if (column === 'event_id' && tool !== 'get_downtime_events' && tables.some(item => matchesEvent(item, event))) {
      return <button type="button" className="ev-link" onClick={() => onOpen({ kind: 'tables', id: event })}>
        Событие № {text} <ArrowUpRight size={15} />
      </button>
    }
    return <span className={value == null ? 'ev-null' : undefined}>{text}</span>
  }

  const visible = rows.filter((row, i) => {
    if (target.machine && target.machine !== row.machine_code) return false
    if (target.shiftName && target.shiftName !== row.shift_name) return false
    if (target.caseId) return row.case_id === target.caseId
    if (target.order) return row.order_code === target.order
    if (target.scenario) return row.scenario === target.scenario
    if (target.interval) return typeof row.recorded_at === 'string' &&
      row.recorded_at >= target.interval.start && row.recorded_at < target.interval.end
    if (target.row != null) return i === target.row
    return !target.at || target.at === row.starts_at
  })
  if (!visible.length) return <p className="ev-empty">В этом интервале записи отсутствуют.</p>
  const vertical = visible.length === 1 && columns.length > 6
  const shifts = shiftColumn(visible, table.period, columns.includes('shift_type'))
  const marked = (row: Record<string, unknown>) =>
    (target.at != null && target.at === row.starts_at) ||
    tool === 'get_downtime_events' && target.id === `downtime_events:${row.event_id}`
  return (
    <div className="ev-grid" role="region" tabIndex={0} aria-label={toolName(tool)}>
      <table aria-label={toolName(tool)}>
        {vertical ? (
          <tbody>{columns.map(column => (
            <tr key={column} className={column === 'event_id' && marked(visible[0]) ? 'ev-marked' : undefined}>
              <th scope="row" title={column}>{columnName(column)}</th>
              <td>{cell(visible[0], column)}</td>
            </tr>
          ))}</tbody>
        ) : (
          <>
            <thead><tr>{columns.map(column => (
              <th key={column} scope="col" title={column}>{column === 'shift_name' ? shifts.heading : columnName(column)}</th>
            ))}</tr></thead>
            <tbody>{visible.map((row, index) => (
              <tr key={index} className={marked(row) ? 'ev-marked' : undefined}>
                {columns.map(column => (
                  <td key={column} className={typeof row[column] === 'number' ? 'ev-number' : undefined}>
                    {column === 'shift_name' && !tool.startsWith('audit') ? shifts.cells[index] : cell(row, column)}
                  </td>
                ))}
              </tr>
            ))}</tbody>
          </>
        )}
      </table>
    </div>
  )
}

function Tables(props: EvidenceProps) {
  const { response, tables, target: { id }, onOpen } = props
  const table = id ? tables.find(item => item.result_id === id || matchesEvent(item, id)) : tables[0]
  const metadata = table?.metadata ?? {}
  const notes = Array.isArray(metadata.notes) ? metadata.notes : metadata.notes ? [metadata.notes] : []
  const incomplete = response.trace.some(step => step.result_id === table?.result_id && step.status === 'incomplete')
  const refIds = Array.isArray(metadata.source_result_ids) ? metadata.source_result_ids : [metadata.shift_result_id]
  const inputs = tables.filter(item => refIds.includes(item.result_id))
  const point = props.target.row == null ? undefined : table?.rows[props.target.row]
  const history = inputs.find(item => item.source_tool === 'action_history')
  const allocation = inputs.find(item => item.source_tool === 'order_allocation')
  const contracts = inputs.find(item => item.source_tool === 'demo_commitments')
  const ledger = inputs.find(item => item.source_tool === 'shift_ledger')
  const peak = typeof point?.peak_window === 'string'
    ? ledger?.rows.find(r => String(r.starts_at).slice(11, 16) === String(point.peak_window).slice(0, 5)) : undefined
  const signals = inputs.find(item => item.source_tool === 'demo_signals')
  return (
    <section className="ev-tables">
      {tables.length > 0 && (
        <SelectField label="Исходная таблица" placeholder="Выберите таблицу" value={table?.result_id ?? ''}
          options={tables.map((item, index) => ({ value: item.result_id, label: (index + 1) + '. ' + tableLabel(item) }))}
          onChange={id => onOpen({ kind: 'tables', id })} />
      )}
      {table ? (
        <>
          <div className="ev-meta">
            <code>{table.source_tool}</code>
            {table.period && <span>{localDates(table.period)}</span>}
            <span>Строк — {table.rows.length}</span>
            {metadata.hours_expected != null && (
              <span>Покрытие — {valueText(metadata.hours_received)}/{valueText(metadata.hours_expected)} ч</span>
            )}
            {typeof metadata.latest_available_hour === 'string' &&
              <span>Последний час — {timeText(metadata.latest_available_hour)} МСК</span>}
            {typeof metadata.window === 'string' && <span>Окно — {metadata.window}</span>}
          </div>
          {(metadata.truncated === true || incomplete || response.status === 'partial') &&
            <div className="ev-warning">
              <AlertTriangle size={16} />
              {metadata.truncated === true ? 'Выборка усечена по лимиту строк.' :
                incomplete ? 'В таблице неполные данные.' : 'Результат расследования предварительный.'}
            </div>}
          {notes.map((note, index) => <p key={index} className="ev-note"><Info size={16} />{valueText(note)}</p>)}
          {typeof metadata.method === 'string' && <p className="ev-note">{metadata.method}</p>}
          <TableData key={table.result_id} table={table} {...props} />
          {allocation && metadata.analysis === 'choices' && typeof point?.scenario === 'string' &&
            <button className="text-button" onClick={() => onOpen({
              kind: 'tables', id: allocation.result_id, scenario: String(point.scenario),
            })}>Распределение по заказам · {point.scenario}</button>}
          {allocation && typeof point?.order_code === 'string' && <button className="text-button" onClick={() => onOpen({
            kind: 'tables', id: allocation.result_id, order: String(point.order_code),
          })}>Все варианты для {point.order_code}</button>}
          {contracts && typeof point?.order_code === 'string' && <button className="text-button" onClick={() => onOpen({
            kind: 'tables', id: contracts.result_id, order: String(point.order_code),
          })}>Срок и ставка {point.order_code}</button>}
          {history && typeof point?.case_id === 'string' && <button className="text-button" onClick={() => onOpen({
            kind: 'tables', id: history.result_id, caseId: String(point.case_id),
          })}>Смены до и после меры {point.case_id}</button>}
          {ledger && peak && <button className="text-button" onClick={() => onOpen({
            kind: 'tables', id: ledger.result_id, at: String(peak.starts_at),
          })}>Проверить час {valueText(point?.peak_window)}</button>}
          {table.source_tool === 'audit' && point && inputs.filter(t => t.source_tool === 'audit_shifts').map(t =>
            <button key={t.result_id} className="text-button" onClick={() => onOpen({kind:'tables', id:t.result_id,
              machine:String(point.machine_code)})}>Смены {String(point.machine_code)} → часы → исходные записи</button>)}
          {signals && point && point.started_at != null && point.ended_at != null && <button className="text-button" onClick={() => onOpen({
            kind: 'tables', id: signals.result_id,
            interval: { start: String(point.started_at), end: String(point.ended_at) },
          })}>Сигналы за {timeText(String(point.started_at))}–{timeText(String(point.ended_at))}</button>}
          {(props.target.at || props.target.caseId || props.target.interval || props.target.row != null ||
            props.target.machine || props.target.order || props.target.scenario) &&
          <button className="text-button" onClick={() => onOpen({ kind: 'tables', id: table.result_id })}>
            {props.target.at ? 'Показать все часы' : 'Показать все строки'}
          </button>}
          {inputs.length > 0 && <div className="ev-meta">
            <span>Использованы таблицы</span>
            {inputs.map(item => (
              <button key={item.result_id} type="button" className="ev-link"
                onClick={() => onOpen({ kind: 'tables', id: item.result_id })}>
                <Table2 size={15} />{tableLabel(item)}
              </button>
            ))}
          </div>}
          <details className="ev-details">
            <summary>Идентификатор и метаданные</summary>
            <pre>{JSON.stringify({ result_id: table.result_id, columns: table.columns, metadata }, null, 2)}</pre>
          </details>
        </>
      ) : <p className="ev-empty">{id ? 'Таблица недоступна в этом ответе.' : 'Для этого ответа нет таблиц.'}</p>}
    </section>
  )
}

function Sources({ response, sources, target, onOpen, tables }: EvidenceProps) {
  const sorted = [...sources].sort((a, b) => relations[a.relation].order - relations[b.relation].order)
  const doc = target.id
    ? sorted.find(item => item.doc_id === target.id || item.chunk_id === target.id || item.source === target.id)
    : sorted[0]
  function openDocument(id: string) {
    onOpen({ kind: 'sources', id })
  }
  if (!sorted.length) return <p className="ev-empty">Для этого ответа нет документов.</p>
  return (
    <div className="ev-library">
      <div className="ev-doc-list" role="group" aria-label="Документы">
        {sorted.map(item => {
          const { label, Icon } = relations[item.relation]
          return (
            <button type="button" key={item.chunk_id} aria-pressed={doc === item}
              onClick={() => openDocument(item.chunk_id)}>
              <span><Icon size={15} />{label}</span>
              {item.title || item.doc_id}
            </button>
          )
        })}
      </div>
      <SelectField className="ev-doc-select" label="Документ" placeholder="Выберите документ" value={doc?.chunk_id ?? ''}
        options={sorted.map(item => ({ value: item.chunk_id, label: item.title || item.doc_id, detail: relations[item.relation].label }))}
        onChange={openDocument} />
      {doc
        ? <DocumentView doc={doc} tables={tables} onOpen={onOpen} response={response} />
        : <p className="ev-empty">Документ недоступен в этом ответе.</p>}
    </div>
  )
}

function DocumentView({ doc, response, tables, onOpen }: Pick<EvidenceProps, 'response' | 'tables' | 'onOpen'> & {
  doc: SourceResponse
}) {
  const { metadata, relation, source } = doc
  const { Icon, label } = relations[relation]
  const included = response.source_ids.some(id => id === doc.chunk_id || id === doc.doc_id)
  const event = tables.some(table => matchesEvent(table, source))
  return (
    <article className="ev-document">
      <div className="ev-meta">
        <strong className={`ev-badge ev-${relation}`}><Icon size={15} />{label}</strong>
        {doc.data_origin === 'synthetic_demo' && <span>Синтетические демоданные</span>}
      </div>
      <h3>{doc.title || doc.doc_id}</h3>
      <div className="ev-meta">
        <span>{documentTypes[metadata.doc_type]}</span>
        <time dateTime={metadata.timestamp}>{localDates(metadata.timestamp)} МСК</time>
      </div>
      {relation === 'historical_analogue' &&
        <p className="ev-warning"><History size={16} />Запись другой смены. Причина текущего события требует отдельной проверки.</p>}
      <div className="ev-excerpt">
        {doc.section_title && <h4>{doc.section_title}</h4>}
        <p>{localDates(doc.content)}</p>
      </div>
      <dl className="ev-facts">
        <div><dt>Станок</dt><dd>{metadata.machine_code ?? '—'}</dd></div>
        <div><dt>Линия</dt><dd>{metadata.line_code ?? '—'}</dd></div>
        <div><dt>Цех</dt><dd>{metadata.workshop_name ?? '—'}</dd></div>
        <div><dt>Смена</dt><dd>{metadata.shift_name ? localDates(metadata.shift_name) : '—'}</dd></div>
        <div><dt>Источник</dt><dd>
          {event ? <button type="button" className="ev-link" onClick={() => onOpen({ kind: 'tables', id: source })}>
            {source} <ArrowUpRight size={15} />
          </button> : source}
        </dd></div>
        <div><dt>Фрагмент документа</dt><dd>{doc.chunk_id}</dd></div>
      </dl>
      <p className="ev-note"><Info size={16} />{included ? 'Документ указан в ответе.' : 'Дополнительный материал для сверки.'}</p>
    </article>
  )
}

function Trace({ response, onOpen }: Pick<EvidenceProps, 'response' | 'onOpen'>) {
  if (!response.trace.length) return <p className="ev-empty">Инструменты не вызывались.</p>
  return (
    <ol className="ev-trace">
      {response.trace.map(({ tool, status, arguments: args, result_id: id }, index) => (
        <li key={index}>
          <span className="ev-index">{index + 1}</span>
          <div>
            <div className="ev-meta">
              <h3>{toolName(tool)}</h3>
              <span className={`ev-badge ${status === 'ok' ? 'ev-ok' : 'ev-warning'}`} title={status}>
                {status === 'ok' ? <CheckCircle2 size={15} /> : <Info size={15} />}
                {Object.hasOwn(statuses, status) ? statuses[status] : status}
              </span>
              {id && response.table_ids.includes(id) && (
                <button type="button" className="ev-link" onClick={() => onOpen({ kind: 'tables', id })}>
                  <Table2 size={15} /> Открыть таблицу
                </button>
              )}
            </div>
            <code>{tool}</code>
            <pre aria-label="Аргументы">{JSON.stringify(args, null, 2)}</pre>
          </div>
        </li>
      ))}
    </ol>
  )
}

export function Evidence(props: EvidenceProps) {
  switch (props.target.kind) {
    case 'tables': return <Tables {...props} />
    case 'sources': return <Sources {...props} />
    case 'trace': return <Trace response={props.response} onOpen={props.onOpen} />
  }
}
