import { useState } from 'react'
import { ChartColumn, Download, FileSpreadsheet, FileText, Table2 } from 'lucide-react'
import { errorText, fetchReport, request, saveFile } from '../../api/client'
import { barScale } from '../../shared/model'
import { reportLayouts, valueText } from '../../shared/format'
import { SelectField } from '../../shared/ui/SelectField'
import { OrderPlanner } from './OrderPlanner'
import type { OpenTarget } from '../evidence/Result'
import type { ChartView, ExportFormat, Report, StoredResultTable } from '../../shared/types'
import './analytics.css'

const studies = [
  ['Глубокое расследование', 'Проведи аудит за последние 14 дней'],
  ['Границы решения', 'Покажи границы решения по заказам'],
  ['Прогноз', 'Спрогнозируй выпуск до конца смены'],
  ['Сроки заказов', 'Какие заказы под риском?'],
  ['Похожие случаи', 'Найди похожие проблемы и покажи, какие меры помогли'],
  ['По минутам', 'Проверь по минутам подачу, скорость и датчик'],
  ['Сравнить станки', 'Сравни S-102 и S-103 с учётом сложности заказов'],
  ['Эффект ремонта', 'Проверь эффект ремонта R-17'],
  ['Окупаемость', 'Когда окупится ремонт?'],
]
const downloads = [
  ['xlsx', 'Excel', FileSpreadsheet], ['docx', 'Word', FileText],
] as const

function chartPeriod(source: StoredResultTable) {
  const shifts = [...new Set(source.rows.map(row => row.shift_name).filter(v => typeof v === 'string'))].sort()
  if (shifts.length < 2) return valueText(source.period)
  return valueText(shifts[0].slice(0, 10)) + ' — ' + valueText(shifts[shifts.length - 1].slice(0, 10)) + ' · МСК'
}

function Bars({ chart, open }: {chart: ChartView; open: OpenTarget}) {
  const scale = barScale(chart.points, chart.keys.includes('utilization_pct') ? 100 : 0)
  return <>
    <div className="plot-key">
      {chart.series.map((name, i) => <span key={name}><i data-tone={i} />{name}, {chart.unit}</span>)}
      <small>Нажмите на строку для проверки данных</small>
    </div>
    <div className="plot-bars">
      {chart.points.map(({ label, values, row }) =>
        <button key={row} onClick={() => open({ kind: 'tables', id: chart.result_id, row })}>
          <span>{valueText(label)}</span>
          <span>{values.map((v, i) => <span className="plot-value" key={i}>
            <span className="plot-track" aria-hidden="true">
              <i style={{ left: scale.zero + '%' }} />
              {v != null && <b data-tone={i} style={scale.bar(v)} />}
            </span>
            <strong aria-label={chart.series[i] + ', ' + (v == null ? 'нет данных' : valueText(v) + ' ' + chart.unit)}
              data-tone={i}>{v == null ? 'Нет данных' : valueText(v)}</strong>
          </span>)}</span>
        </button>)}
    </div>
  </>
}

export function Analytics({ report, token, ask, open, disabled, custom, openJournal, versionSaved, onVersionSaved }: {
  report?: Report; token: string; ask: (q: string) => void; open: OpenTarget; disabled: boolean; custom: boolean
  openJournal?: () => void; versionSaved: boolean; onVersionSaved: (report: string, version: string) => void
}) {
  const pub = report?.response.publication
  const [expanded, setExpanded] = useState(pub?.expanded ?? false)
  const [index, setIndex] = useState(0)
  const [layout, setLayout] = useState(report?.title.toLowerCase().includes('планёрк') ? 'meeting' : 'daily')
  const [saving, setSaving] = useState<ExportFormat>()
  const [error, setError] = useState('')
  const [savingVersion, setSavingVersion] = useState(false)
  const chart = pub?.charts[index]
  const source = report?.tables.find(t => t.result_id === chart?.result_id)
  const orders = pub?.charts.length === 3 && report?.tables[0]?.source_tool === 'analyze_production' ? report?.tables.find(t => t.metadata.order_controls) : undefined

  async function saveVersion() {
    if (!pub) return
    setSavingVersion(true)
    setError('')
    try {
      const { id } = await request<{ id: string }>('/api/workspace/versions', token, { report: pub.id })
      onVersionSaved(pub.id, id)
    } catch (reason) { setError(errorText(reason)) } finally { setSavingVersion(false) }
  }

  async function save(format: ExportFormat) {
    if (!pub) return
    setSaving(format)
    setError('')
    try {
      saveFile(await fetchReport(pub.id, format, index, token, layout, custom), pub.title, format)
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setSaving(undefined)
    }
  }

  return <section className="analytics card" aria-label="Аналитика и отчёты">
    <div className="analysis-actions">
      {chart && <button aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        <ChartColumn size={17} />График
      </button>}
      {studies.map(([label, q]) => <button key={label} disabled={disabled} title={q} onClick={() => ask(q)}>
        {label}
      </button>)}
      {openJournal && <button type="button" disabled={disabled} onClick={openJournal}>Журнал смены</button>}
      {pub && <div className="exports">
        <SelectField label="Шаблон документа" value={layout} onChange={setLayout}
          options={reportLayouts} disabled={disabled || !!saving} />
        {downloads.map(([ext, label, Icon]) => <button key={ext} disabled={disabled || !!saving}
          className={pub.formats.includes(ext) ? 'requested' : ''} onClick={() => save(ext)}>
          <Icon size={16} />{saving === ext ? 'Загрузка…' : label}<Download size={13} />
        </button>)}
        {report?.response.data_origin !== 'uploaded' && !versionSaved &&
          <button type="button" disabled={disabled || savingVersion} onClick={saveVersion}>
            Сохранить отчёт
          </button>}
      </div>}
    </div>
    {pub?.checks?.length ? <div className="proof-strip">{pub.checks.map(v => <span key={v}>✓ {v}</span>)}</div> : null}
    {error && <p role="alert">{error}</p>}
    {expanded && pub && chart && <div className="analysis-plot">
      {orders && pub.charts.length === 3 && <OrderPlanner main={orders} charts={pub.charts}
        active={index} select={setIndex} ask={ask} disabled={disabled} />}
      <div className="plot-header">
        {!orders && pub.charts.length > 1 ? <SelectField label="Показатель графика" value={String(index)}
          options={pub.charts.map((c, i) => ({ value: String(i), label: c.title }))}
          onChange={v => setIndex(Number(v))} /> : <h2>{chart.title}</h2>}
        {source && <span>{chartPeriod(source)}</span>}
        <button className="text-button" onClick={() => open({ kind: 'tables', id: chart.result_id })}>
          <Table2 size={16} />Таблица
        </button>
      </div>
      <Bars chart={chart} open={open} />
    </div>}
  </section>
}
