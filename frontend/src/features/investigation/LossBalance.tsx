import { ArrowUpRight, ListChecks, MessageSquarePlus } from 'lucide-react'
import { timeText, valueText } from '../../shared/format'
import { latest } from '../../shared/model'
import type { OpenTarget } from '../evidence/Result'
import type { Row, StoredResultTable } from '../../shared/types'
import './losses.css'

interface Props {
  tables: StoredResultTable[]
  open: OpenTarget
  ask: (question: string) => void
  disabled: boolean
}

export function LossBalance({ tables, open, ask, disabled }: Props) {
  const ledger = latest(tables, 'reconcile_losses')
  const hours = latest(tables, 'get_shift_hours')
  const events = latest(tables, 'get_downtime_events')
  const peak = latest(tables, 'diagnose_anomalies')?.rows[0]
  const ranked = latest(tables, 'get_production_metrics')
  const summary = ledger?.metadata.summary as Row | undefined
  if (!ledger || !summary || !hours) return null
  const meta = ledger.metadata
  const peers = meta.peers as Row[]
  const partial = summary.shift_gap_qty == null
  const entries = [
    ['quality_qty', 'Брак в дефиците', 'loss-quality'],
    ['stop_qty', 'Простой · оценка', 'stop'],
    ['residual_qty', 'Не объяснено', 'remainder'],
  ]
  const bar = entries.every(([key]) => summary[key] != null) && entries.some(([key]) => Number(summary[key]) > 0)
  const show = (table: StoredResultTable, at?: string) => open({ kind: 'tables', id: table.result_id, at })
  const raw = hours.rows[0]
  return <section className="card balance" aria-label="Баланс потерь">
    <div className="row-between">
      <h2>{partial ? 'Баланс за известные часы' : 'Баланс смены'}</h2>
      <button className="text-button" onClick={() => show(ledger)}>По часам <ArrowUpRight size={15} /></button>
    </div>
    <div className="balance-scope">
      {valueText(meta.machine_code)} · {valueText(ledger.period)} · {timeText(String(raw.start_time))}–{timeText(String(raw.end_time))} МСК
      {ranked && <button className="text-button" onClick={() => show(ranked)}>Сравнить смены <ArrowUpRight size={14} /></button>}
    </div>
    <p>{valueText(summary.verdict)} {peak?.overlap_min === 0 && peak.finding ? valueText(peak.finding) : null}</p>
    {typeof summary.bounds === 'string' && <p className="loss-bounds">{summary.bounds}</p>}
    <button className="loss-equation" onClick={() => show(hours)}>
      План {valueText(summary.planned_qty)} − годные {valueText(summary.actual_qty)} = <b>{valueText(summary.gap_qty)} шт.</b>
      <ArrowUpRight size={15} />
    </button>
    {bar && <div className="loss-bar" aria-hidden="true">
      {entries.map(([key, , tone]) => <i key={key} className={tone} style={{ flex: Number(summary[key]) }} />)}
    </div>}
    <div className="loss-parts">
      {entries.map(([key, label, tone]) =>
        <button key={key} onClick={() => show(ledger)}><span><i className={tone} />{label}</span>
          <strong>{valueText(summary[key])}{summary[key] != null && ' шт.'}</strong></button>)}
    </div>
    {Number(summary.surplus_qty) > 0 && <p>Из суммы вычтен перевыпуск за отдельные часы — {valueText(summary.surplus_qty)} шт.</p>}
    <div className="loss-action"><ListChecks size={18} /><div>
      <p>{valueText(summary.next_step)}</p>
      {typeof summary.check_window === 'string' && <button className="text-button" disabled={disabled}
        onClick={() => ask('Проверь по минутам ' + meta.machine_code + ' ' + ledger.period + ' ' + summary.check_window)}>
        Проверить по минутам {summary.check_window} <ArrowUpRight size={14} />
      </button>}
    </div></div>
    <details>
      <summary>Как посчитано и с чем сравнили</summary>
      <p>{valueText(meta.method)}</p>
      {summary.stop_only_qty != null && <p>Проверка версии «только простой» даёт {valueText(summary.stop_only_qty)} шт.
        В каждом часу берём меньшую из двух величин — положительный дефицит до учёта брака и план за время остановки.
        Эта отдельная оценка не входит в сумму повторно.</p>}
      <p>Всего зарегистрировано брака за известные часы — {valueText(summary.defect_qty)} шт.
        Доля среди всех изготовленных (годные + брак) — {summary.defect_rate_pct == null ? 'не рассчитана' : valueText(summary.defect_rate_pct) + '%'}.</p>
      <p>{valueText(meta.baseline)} Отбор по станку, типу смены, длительности, плану, изделию {valueText(raw.product_code)} и режиму «{valueText(raw.operating_mode)}». Только полные смены до начала выбранной, до пяти последних.</p>
      {peers.length > 0 && <div className="loss-scroll">
        <table><thead><tr><th>Базовая смена</th><th>Часы</th><th>План, шт.</th><th>Годные, шт.</th><th>Брак, шт.</th></tr></thead>
          <tbody>{peers.map(row => <tr key={String(row.shift_name)}>
            {['shift_name', 'hours_received', 'planned_qty', 'actual_qty', 'defect_qty'].map(key =>
              <td key={key}>{valueText(row[key])}</td>)}
          </tr>)}</tbody>
        </table>
      </div>}
    </details>
    <details>
      <summary>Интервалы и исходные записи</summary>
      <div className="loss-scroll">
        <table><thead><tr><th>Час, МСК</th><th>Разница, шт.</th><th>Брак¹</th><th>Простой¹</th><th>Остаток¹</th><th>События</th></tr></thead>
          <tbody>{ledger.rows.map(row => <tr key={String(row.starts_at)}>
            <td><button className="text-button" onClick={() => show(hours, String(row.starts_at))}>
              {timeText(String(row.starts_at))} <ArrowUpRight size={14} /></button></td>
            {['gap_qty', 'quality_qty', 'stop_qty', 'residual_qty'].map(key =>
              <td key={key}>{valueText(row[key])}</td>)}
            <td>{events && Array.isArray(row.event_ids) && row.event_ids.map(id =>
              <button key={id} className="text-button" onClick={() => open({ kind: 'tables', id: 'downtime_events:' + id })}>
                № {id} <ArrowUpRight size={14} /></button>)}</td>
          </tr>)}</tbody>
        </table>
      </div>
      <p>¹ Вклад в дефицит, шт. Прочерк означает отсутствие данных. Нажмите на час для проверки строки выпуска.</p>
    </details>
    <div className="loss-follow">
      {['Разбей брак по причинам', 'Покажи простои дольше 30 минут'].map(q =>
        <button key={q} className="text-button" disabled={disabled} onClick={() => ask(q)}><MessageSquarePlus size={15} />{q}</button>)}
    </div>
  </section>
}
