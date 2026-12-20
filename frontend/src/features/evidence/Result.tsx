import { ArrowUpRight } from 'lucide-react'
import { TableData, type EvidenceTarget } from './Evidence'
import { ScenarioResult } from '../investigation/Scenario'
import { engines, factTable, isDatabaseRef, isTableRef, latest } from '../../shared/model'
import type { Fact, QueryResponse, Report, Row } from '../../shared/types'
import { shiftColumn, toolName, valueText } from '../../shared/format'
import { recentFirst } from '../../shared/scope'

export type Target = EvidenceTarget | { kind: 'facts' }
export type OpenTarget = (target: Target) => void

const statuses = {
  ok: 'Завершено', partial: 'Предварительные данные', clarification: 'Нужно уточнение',
  no_data: 'Нет данных', error: 'Ошибка',
}

export function Status({ status }: { status: QueryResponse['status'] }) {
  return <span className={'status ' + status} role="status">{statuses[status]}</span>
}

export function AnswerText({ text }: { text: string }) {
  return <span className="raw-text">{text.split(/(\*\*[^*\n]+\*\*)/g).map((part, i) =>
    i % 2 ? <strong key={i}>{part.slice(2, -2)}</strong> : part)}</span>
}

function provenance(response: QueryResponse) {
  if (response.data_origin === 'uploaded') return 'Расчёт по вашим файлам'
  if (response.data_origin === 'personal') return 'Записи личного журнала'
  if (response.answer_source === 'model') return 'Ответ ' + engines[response.engine]
  if (response.answer_source === 'tool' || response.engine === 'demo') return 'Расчёт по данным'
  return 'Движок — ' + engines[response.engine]
}

export function EvidenceLinks({ report, open, selected }: { report: Report; open: OpenTarget; selected?: string }) {
  const items = [
    { kind: 'facts', label: 'Факты', count: report.response.facts.length },
    { kind: 'tables', label: 'Таблицы', count: report.tables.length },
    { kind: 'sources', label: 'Источники', count: report.sources.length },
    { kind: 'trace', label: 'Шаги агента', count: report.response.trace.length },
  ] as const
  return <div className="evidence-links">
    {items.map(({ kind, label, count }) => <button type="button" key={kind}
      aria-pressed={selected ? kind === selected : undefined} onClick={() => open({ kind })}>
      {label} <span>{count}</span>
    </button>)}
  </div>
}

function factLinks(fact: Fact, report: Report) {
  const own = factTable(fact, report.tables)
  const refs = own ? [own.result_id, ...fact.source_ids] : fact.source_ids
  const links = new Map<string, { label: string; target?: EvidenceTarget }>()
  for (const id of refs) {
    if (/^downtime_events:\d+$/.test(id)) {
      links.set(id, { label: 'Событие № ' + id.split(':')[1], target: { kind: 'tables', id } })
    } else if (isDatabaseRef(id)) {
      const data = own ?? latest(report.tables, id.startsWith('production_metrics') ? 'get_production_metrics' : 'get_downtime_events')
      if (data) links.set(data.result_id, { label: toolName(data.source_tool), target: { kind: 'tables', id: data.result_id } })
      else links.set(id, { label: id })
    } else {
      const table = report.tables.find(t => t.result_id === id)
      const source = report.sources.find(s => s.doc_id === id || s.chunk_id === id)
      if (table) links.set(id, { label: toolName(table.source_tool), target: { kind: 'tables', id } })
      else if (source) links.set(id, { label: source.title || id, target: { kind: 'sources', id } })
      else links.set(id, { label: isTableRef(id) ? 'Таблица без строк или недоступна' : 'Источник недоступен — ' + id })
    }
  }
  return links
}

export function Facts({ report, open }: { report: Report; open: OpenTarget }) {
  return <div className="facts">
    <div className="row-between">
      <h3>Текст ответа</h3>
      <span className="status">{provenance(report.response)}</span>
    </div>
    <p><AnswerText text={report.response.text} /></p>
    {report.response.notes.map((note, i) => <p className="notice" key={i}>{note}</p>)}
    {report.response.facts.map((fact, i) => <div key={i} className="fact">
      <div className="row-between"><span>{fact.label}</span>
        <b>{fact.value == null ? 'Не рассчитано' : valueText(fact.value) + (fact.unit ? ' ' + fact.unit : '')}</b>
      </div>
      <div>{Array.from(factLinks(fact, report)).map(([id, link]) => link.target
        ? <button className="text-button" key={id} title={id} onClick={() => open(link.target!)}>{link.label}<ArrowUpRight size={13} /></button>
        : <small key={id}>{link.label}</small>)}</div>
    </div>)}
  </div>
}

export function Notes({ report, scenario }: { report: Report; scenario?: boolean }) {
  const warnings = [...report.warnings]
  const notes = report.response.notes.filter(note => note !== report.response.text &&
    !(scenario && note.startsWith('Оценка условна при наличии персонала')) &&
    !(scenario && note === 'По заданным фильтрам и периоду данные в БД не найдены.' &&
      latest(report.tables, 'diagnose_anomalies')?.rows[0]?.finding === 'За смену в журнале нет зарегистрированных простоев.'))
  return <>
    {warnings.map((text, i) => <p className="notice warning" key={i} role="alert">{text}</p>)}
    {notes.map((text, i) => <p className="notice" key={i}>{text}</p>)}
  </>
}

export function Verdict({ report, diagnosis, open }: { report: Report; diagnosis?: Row; open: OpenTarget }) {
  const { response } = report
  const structured = diagnosis?.finding && response.engine === 'demo' && !report.tables.some(
    table => table.source_tool === 'reconcile_losses')
  const inspection = report.sources.find(s => s.relation === 'current_event')
  const overlap = Number(diagnosis?.overlap_min)
  const finding = overlap > 0 && diagnosis?.finding === 'Простой пересекается с окном максимального недовыпуска.'
    ? 'В период недовыпуска станок простаивал ' + valueText(overlap) + ' мин.'
    : valueText(diagnosis?.finding)
  return <section className="verdict" aria-label="Вывод">
    <span className="status">{provenance(response)}</span>
    {structured ? <div className="answer">
      <p>{finding} {diagnosis.inspection ? valueText(diagnosis.inspection) : null}</p>
      {diagnosis.defect_qty != null && <p className="quality">
        Брак в период недовыпуска <b>{valueText(diagnosis.defect_qty)} шт ({valueText(diagnosis.defect_rate_pct)}%)</b>
        , в остальные часы <b>{valueText(diagnosis.outside_defect_rate_pct)}%</b>.
      </p>}
    </div> : <p className="answer preview-text"><AnswerText text={response.text} /></p>}
    <Notes report={report} scenario />
    <div className="summary-links">
      <button type="button" className="text-button" onClick={() => open({ kind: 'facts' })}>Полный ответ</button>
      <button type="button" className="text-button" onClick={() => open({ kind: 'tables' })}>Таблицы</button>
      {inspection && <button type="button" className="text-button"
        onClick={() => open({ kind: 'sources', id: inspection.doc_id })}>Запись осмотра</button>}
    </div>
  </section>
}

function ProductionList({ rows, ranked }: { rows: Row[]; ranked: boolean }) {
  const ordered = ranked ? rows : recentFirst(rows)
  const shifts = shiftColumn(ordered)
  const hasLine = rows.some(row => Object.hasOwn(row, 'line_code'))
  const hasDowntime = rows.some(row => Object.hasOwn(row, 'downtime_min'))
  return <div className="ev-grid production-list" tabIndex={0} role="region" aria-label="Выпуск по сменам">
    <table>
      <thead><tr><th scope="col">{shifts.heading}</th>{hasLine && <th scope="col">Линия</th>}
        <th scope="col">Станок</th><th scope="col">План, шт</th>
        <th scope="col">Выпуск, шт</th><th scope="col">Брак, шт</th><th scope="col">Доля брака</th>
        <th scope="col">Отклонение</th>{hasDowntime && <th scope="col">Простой, мин</th>}</tr></thead>
      <tbody>{ordered.map((row, index) => {
        const complete = row.record_count === (row.hours_expected ?? 8)
        const delta = row.plan_deviation_pct
        return <tr key={index}>
          <td>{shifts.cells[index]}</td>{hasLine && <td>{valueText(row.line_code)}</td>}
          <td>{valueText(row.machine_code)}</td>
          <td>{valueText(row.planned_qty)}</td><td>{valueText(row.actual_qty)}</td><td>{valueText(row.defect_qty)}</td>
          <td>{complete && typeof row.defect_rate_pct === 'number' ? valueText(row.defect_rate_pct) + '%' : '—'}</td>
          <td>{complete && typeof delta === 'number' ? valueText(delta) + '%' : '—'}</td>
          {hasDowntime && <td>{valueText(row.downtime_min)}</td>}
        </tr>
      })}</tbody>
    </table>
  </div>
}

export function OtherResult({ report, open, onClarify }: { report: Report; open: OpenTarget; onClarify: () => void }) {
  const { response, tables, sources, calculation } = report
  const kpiTable = tables.find(t => t.source_tool === 'shopfloor_metrics')
  const table = kpiTable ?? tables.find(t => t.result_id === response.table_ids[0])
  const hasRows = table && table.rows.length > 0
  const line = calculation === 'get_production_metrics' && report.title !== toolName(calculation)
    ? response.trace[0]?.arguments.line_code : undefined
  const isList = table?.source_tool === 'get_production_metrics' && (response.engine === 'demo' || report.kind === 'query') &&
    (!calculation || !!line) &&
    ['shift_name', 'machine_code', 'planned_qty', 'actual_qty', 'defect_qty'].every(key => table.columns.includes(key))
  const heading = response.status === 'ok' || response.status === 'partial'
    ? (isList ? (line ? 'Выпуск на линии ' + line : 'Выпуск по сменам') :
      calculation ? toolName(calculation) : typeof table?.metadata.title === 'string'
        ? table.metadata.title : table ? toolName(table.source_tool) : 'Ответ на вопрос')
    : statuses[response.status]
  return <section className="card other-result">
    <div className="report-heading"><h1>{heading}</h1><span className="status">{provenance(response)}</span></div>
    {(report.kind === 'query' || (!!line && !hasRows)) && <p className="asked">{report.title}</p>}
    {report.kind === 'investigations' && report.shift && <p className="asked">
      {report.shift.machine_code}, {valueText(report.shift.shift_date)}, {report.shift.shift_type === 'day' ? 'дневная' : 'ночная'} смена
    </p>}
    {(!isList || report.kind === 'query') && !(hasRows && calculation && response.status === 'ok') &&
      <p className="answer"><AnswerText text={response.text} /></p>}
    {response.status === 'clarification' &&
      <button className="secondary" type="button" onClick={onClarify}>Уточнить вопрос</button>}
    <Notes report={report} />
    {hasRows && calculation === 'run_what_if_scenario' && <div className="calculated-scenario">
      <ScenarioResult row={table.rows[0]} onOpen={() => open({ kind: 'tables', id: table.result_id })} />
    </div>}
    {hasRows && calculation !== 'run_what_if_scenario' && (isList ? <>
      {table.rows.some(row => row.record_count !== (row.hours_expected ?? 8)) &&
        <p className="notice warning">По части смены нет данных. План и выпуск указаны за часы с записями.</p>}
      <ProductionList rows={table.rows} ranked={response.trace.some(step =>
        step.result_id === table.result_id && step.arguments.sort_by === 'plan_deviation_pct')} />
    </> : (kpiTable || !response.publication?.charts.length) && <TableData response={response} sources={sources} tables={tables} table={table}
      target={{ kind: 'tables', id: table.result_id }} onOpen={open} />)}
    {(hasRows || response.trace.length > 0 || sources.length > 0) &&
      <div className="summary-links">
        <button type="button" className="text-button" onClick={() => open({ kind: 'facts' })}>Полный ответ</button>
        {hasRows && <button type="button" className="text-button" onClick={() => open({ kind: 'tables' })}>Все таблицы</button>}
        {!!sources.length && <button type="button" className="text-button" onClick={() => open({ kind: 'sources' })}>Источники</button>}
        {!!response.trace.length && <button type="button" className="text-button" onClick={() => open({ kind: 'trace' })}>Шаги агента</button>}
      </div>}
  </section>
}
