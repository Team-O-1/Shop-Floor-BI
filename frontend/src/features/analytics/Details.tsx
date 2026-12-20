import type { Workspace } from '../../app/useWorkspace'
import { valueText, timeText } from '../../shared/format'
import type { Report, Row } from '../../shared/types'
import type { OpenTarget } from '../evidence/Result'
import '../../shared/ui/studio.css'
import './details.css'

export function Details({ report, open, s }: { report: Report; open: OpenTarget; s: Workspace }) {
  const audit = report.tables.find(t => t.source_tool === 'audit')
  const causes = report.tables.find(t => t.source_tool === 'audit_causes')
  const why = report.tables.find(t => t.source_tool === 'audit_why')
  const shifts = report.tables.find(t => t.source_tool === 'audit_shifts')
  const jobs = report.tables.find(t => t.source_tool === 'schedule_jobs')
  const ideas = report.tables.find(t => t.source_tool === 'audit_ideas')
  if (!shifts && !jobs) return null
  const machines = [...new Set(shifts?.rows.map(r => String(r.machine_code)))]
  const slots = [...new Set(shifts?.rows.map(r => String(r.shift_name)))]
  const cells = new Map(shifts?.rows.map(r => [r.machine_code + '/' + r.shift_name, r]))
  const clock = (v: unknown) => Date.parse(String(v) + 'Z')
  const first = report.tables.find(t => t.source_tool === 'schedule_inputs')?.rows[0]
  const start = clock(first?.start_time)
  const stop = Math.max(clock(first?.end_time), ...(jobs?.rows.map(r => clock(r.ended_at)) ?? []))
  function drill(row: Row) {
    void s.ask('Почему ' + row.machine_code + ' отстал от плана ' + String(row.shift_name).slice(0, 10)
      + (row.shift_type === 'day' ? ' дневная смена?' : ' ночная смена?'))
  }
  return <section className="studio-inner card">
    {audit && <><h2>Станки · полные смены</h2><p>{valueText(audit.period)}</p>
      <div className="audit-cards">{audit.rows.map((r, i) => <button key={i} onClick={() => open({ kind:'tables', id:audit.result_id, row:i })}>
        <strong>{String(r.machine_code)} ↗</strong>
        <b>{valueText(r.actual_qty)} <small>из {valueText(r.planned_qty)} шт.</small></b>
        <span>Брак {valueText(r.defect_rate_pct)}% · OEE {r.oee_pct == null ? '—' : valueText(r.oee_pct)+'%'}</span>
        <span>Маржа под риском {valueText(r.exposure)} ₽</span>
      </button>)}</div></>}
    {shifts && <><h2>Потери по сменам</h2><p>Дни слева направо, д — день, н — ночь. Нажмите на смену для расследования. Цвет показывает недовыпуск от 0 до 30% плана. Штриховка — нет оценки.</p>
      <div className="heat">{machines.map(m => <div key={m}><b>{m}</b>{slots.map((slot, i) => {
        const r = cells.get(m + '/' + slot)
        if (!r) return <button key={i} title={slot+' · нет смены'} disabled>—</button>
        const loss = typeof r.gap_qty === 'number' && Number(r.planned_qty) > 0 ? Math.max(0, r.gap_qty/Number(r.planned_qty)) : null
        const title = String(r.shift_name)+' · '+(loss == null ? 'нет оценки' : valueText(+(loss*100).toFixed(2))+'%')
        return <button key={i} title={title} aria-label={m+' '+title} disabled={s.disabled} onClick={() => drill(r)}
          style={{ background: loss == null ? undefined : 'hsl('+(164-Math.min(1,loss/.3)*155)+' 60% 70%)' }}>{slot.slice(8,10)}{r.shift_type === 'day' ? 'д' : 'н'}</button>
      })}</div>)}</div>
      {ideas?.rows.slice(0, 3).map((r, i) => <article key={i}>
        <button onClick={() => open({ kind:'tables', id: ideas.result_id, row:i })}>{String(r.machine_code)} · резерв {valueText(r.loss_qty)} шт.</button>
        <span>{String(r.next_step)}</span><button disabled={s.disabled} onClick={() => drill(r)}>Разобрать смену</button>
      </article>)}</>}
    {causes && why && <details><summary>Проверить версии по худшей смене</summary>
      <p>Причина требует подтверждения. Необъяснённый остаток включён в ветвь подачи и режима как направление проверки.</p>
      <div className="cause-map">{causes.rows.map((r, i) => <button key={i} onClick={() => open({kind:'tables', id:causes.result_id, row:i})}>
        <strong>{String(r.category)}</strong><span>{String(r.next_step)}</span>
      </button>)}</div>
      {why.rows.map((r, i) => <p key={i}><b>{String(r.question)}</b> {String(r.outcome)}</p>)}
    </details>}
    {jobs && <><h2>Партии по времени · МСК</h2>{jobs.rows.map((r, i) => <div className="gantt" key={i}>
      <span>{String(r.scenario)} · {String(r.machine_code)}</span>
      <div><button title={String(r.order_code)} style={{ left: 100*(clock(r.started_at)-start)/(stop-start)+'%',
        width: 100*(clock(r.ended_at)-clock(r.started_at))/(stop-start)+'%' }} onClick={() => open({ kind: 'tables', id:jobs.result_id, row:i })}>{String(r.order_code)}</button></div>
      <span>{timeText(String(r.started_at))}–{timeText(String(r.ended_at))} · {valueText(r.ordered_qty)} шт.</span>
    </div>)}</>}
    <details><summary>Этапы и источники</summary>{report.response.trace.map((t, i) =>
      <button key={i} disabled={!t.result_id} onClick={() => open({kind:'tables', id:t.result_id!})}>{t.status === 'ok' ? '✓ ' : '○ '}{t.tool}</button>)}</details>
  </section>
}
