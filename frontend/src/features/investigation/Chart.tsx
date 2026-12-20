import { useState, type CSSProperties } from 'react'
import { Maximize2 } from 'lucide-react'
import { signed, timeText, valueText } from '../../shared/format'
import { hourlyLoss, latest, minutesOfDay, rangeOnAxis } from '../../shared/model'
import type { Row, StoredResultTable } from '../../shared/types'
import './chart.css'

interface ChartProps {
  hours: StoredResultTable
  diagnosis?: StoredResultTable
  downtime?: StoredResultTable
  onExpand?: () => void
  onTable: (id: string, row?: number) => void
}

export function ShiftMetrics({ tables, onTable }: { tables: StoredResultTable[]; onTable: (id: string) => void }) {
  const diagnosis = latest(tables, 'diagnose_anomalies')
  const downtime = latest(tables, 'get_downtime_events')
  const hours = latest(tables, 'get_shift_hours')
  const row = diagnosis?.rows[0]
  if (!row) return null
  const delta = row.plan_deviation_pct
  const incomplete = row.hours_received !== row.hours_expected
  const duration = downtime?.rows.find(event => event.event_id === row.event_id)?.duration_min
    ?? downtime?.rows[0]?.duration_min
  const metrics = [
    { label: incomplete ? 'Выпуск за ' + row.hours_received + ' ч' : 'Годный выпуск',
      value: row.actual_qty, unit: 'шт', link: hours },
    { label: 'План смены', value: row.planned_qty, unit: 'шт', link: hours },
    { label: 'Отклонение', tone: Number(delta) < 0 ? 'red' : Number(delta) > 0 ? 'green' : '',
      value: typeof delta === 'number' ? signed(delta) + '%' : null, unit: '', link: diagnosis },
    { label: 'Простой', value: duration, unit: 'мин', link: downtime ?? diagnosis },
  ]
  return <section className="metrics" aria-label="Итоги смены">
    {metrics.map(({ label, tone, value, unit, link }) =>
      <button key={label} className={'metric ' + (tone ?? '')} type="button" onClick={() => link && onTable(link.result_id)}
        title={label + ' — открыть таблицу'}>
        <span>{label}</span>
        {value != null ? <strong>{valueText(value)}{unit && <small>{unit}</small>}</strong> :
          <strong className="missing-value">{label === 'Отклонение' ? 'Не рассчитано' : '—'}</strong>}
      </button>)}
  </section>
}

function hourRange(row: Row) {
  return [timeText(String(row.starts_at)), timeText(String(row.ends_at))].join('–')
}
function eventRange(row: Row) {
  return [timeText(String(row.started_at)), row.ended_at ? timeText(String(row.ended_at)) : '…'].join('–')
}

export function Chart({ hours, downtime, diagnosis, onExpand, onTable }: ChartProps) {
  const { metadata, rows } = hours
  const [active, setActive] = useState<number>()
  const data = diagnosis?.rows[0]
  const eventRows = downtime?.rows ?? []
  const chosen = eventRows.find(row => row.event_id === data?.event_id) ?? eventRows[0]
  const loss = typeof data?.loss_window === 'string' ? data.loss_window : undefined
  const origin = timeText(String(rows[0].starts_at))
  const end = timeText(String(rows[rows.length - 1].ends_at))
  const span = (minutesOfDay(end) - minutesOfDay(origin) + 1440) % 1440 || rows.length * 60
  const position = (range: string) => {
    const [a, b] = range.split('–')
    return rangeOnAxis(a, b, origin, span)
  }
  const max = Math.max(...rows.flatMap(row => [row.planned_qty, row.actual_qty, row.defect_qty].map(n => Number(n) || 0)))
  const step = Math.max(5, Math.ceil(max / 25) * 5)
  const height = (qty: unknown) => (100 * Number(qty) / (step * 6)) + '%'
  const plan = rows[0].planned_qty
  const fixedPlan = plan != null && rows.every(row => row.planned_qty === plan)
  const complete = metadata.hours_received === metadata.hours_expected
  const last = typeof metadata.latest_available_hour === 'string' ? timeText(metadata.latest_available_hour) : undefined
  return <section className={'shift-chart' + (onExpand ? '' : ' expanded-chart')}>
    <div className="chart-head">
      <h2>Выпуск по часам, шт</h2>
      <button type="button" className={'coverage' + (complete ? '' : ' incomplete')} onClick={() => onTable(hours.result_id)}
        title={'Открыть почасовую таблицу' + (last ? '. Последний час ' + last : '')}>
        {valueText(metadata.hours_received)} из {valueText(metadata.hours_expected)} ч
      </button>
      {onExpand && <button className="icon-button expand-chart" title="Развернуть график" aria-label="Развернуть график"
        onClick={onExpand}><Maximize2 size={17} /></button>}
    </div>
    <div className="chart-layout">
      <div className="legend">
        <span><i className="lg-actual" />Годный выпуск</span>
        <span><i className="lg-plan" />План{fixedPlan && ' ' + valueText(plan)}</span>
        <span><i className="lg-defect" />Брак</span>
        {(!complete || loss || chosen) && <div className="legend-events">
          {!complete && <span><i className="no-data" />Нет данных</span>}
          {loss && diagnosis && <button type="button" onClick={() => onTable(diagnosis.result_id)}>
            <i className="lg-loss" />Недовыпуск<b>{loss}</b>
          </button>}
          {chosen && downtime && <button type="button" onClick={() => onTable(downtime.result_id)}>
            <i className="lg-downtime" />Простой<b>{eventRange(chosen)}</b>
          </button>}
        </div>}
      </div>
      <div className="plot-scroll">
        <div className="plot" aria-label="Почасовые значения" role="group">
          {[0, 2, 4, 6].map(i => <div key={i} className="gridline" style={{ bottom: height(step * i) }}>
            <span>{valueText(step * i)}</span>
          </div>)}
          {eventRows.map((row, i) => {
            const range = position(eventRange(row))
            return range && <div className="downtime-region" style={range} key={i} />
          })}
          {fixedPlan && <span className="plan-line" style={{ bottom: height(plan) }} />}
          {rows.map((row, i) => {
            const missing = row.actual_qty == null
            const actual = Number(row.actual_qty) || 0
            const planned = Number(row.planned_qty) || 0
            const start = timeText(String(row.starts_at))
            const gap = hourlyLoss(loss, start, row)
            const barType = actual === 0 ? ' zero' : actual < step ? ' short' : ''
            const labelY = planned > actual && planned - actual < step ? planned : actual
            const range = hourRange(row)
            const label = (n: unknown) => n == null ? 'нет данных' : valueText(n) + ' шт'
            return <button type="button" key={range}
              className={'hour' + (missing ? ' is-missing' : '')}
              style={{ '--bar-y': height(actual), '--label-y': height(labelY) } as CSSProperties}
              aria-label={range + ', план ' + label(row.planned_qty) + ', годный выпуск ' + label(row.actual_qty) +
                ', брак ' + label(row.defect_qty) + (gap ? ', недовыпуск ' + label(gap) : '') + '. Открыть таблицу.'}
              onMouseEnter={() => setActive(i)} onMouseLeave={() => setActive(undefined)}
              onFocus={() => setActive(i)} onBlur={() => setActive(undefined)}
              onKeyDown={e => { if (e.key === 'Escape') setActive(undefined) }} onClick={() => onTable(hours.result_id, i)}>
              <span className="x-label">{start}</span>
              {!fixedPlan && row.planned_qty != null && <span className="plan-line" style={{ bottom: height(row.planned_qty) }} />}
              {missing ? <span className="bar-missing no-data" aria-hidden="true"
                style={{ height: row.planned_qty ? height(row.planned_qty) : undefined }} /> : <>
                {gap > 0 && <span aria-hidden="true" className="hour-loss-bar" style={{ height: height(gap) }} />}
                <span className={'actual-bar' + barType} />
                <b className="actual-label">{valueText(row.actual_qty)}</b>
                {Number(row.defect_qty) > 0 && <span className="defect-bar" style={{ height: height(row.defect_qty) }}>
                  <b>{valueText(row.defect_qty)}</b>
                </span>}
              </>}
              {active === i && <span role="tooltip" className={'hour-tooltip' + (i < rows.length / 2 ? '' : ' align-left')}>
                <strong>{range}</strong>
                <span>План <b>{label(row.planned_qty)}</b></span>
                <span>Годные <b>{label(row.actual_qty)}</b></span>
                {gap > 0 && <span>Недовыпуск <b>{label(gap)}</b></span>}
                <span>Брак <b>{label(row.defect_qty)}</b></span>
              </span>}
            </button>
          })}
          <span className="x-label final-hour">{end}</span>
        </div>
      </div>
    </div>
    {!onExpand && chosen && data?.overlap_min != null && <p className="overlap">
      {data.overlap_min === 0 ? 'Простой и недовыпуск не пересекались (0 мин).' :
        'Простой совпал с недовыпуском на ' + valueText(data.overlap_min) + ' мин.'}
    </p>}
  </section>
}
