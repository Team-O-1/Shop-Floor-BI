import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ArrowUpRight, BellRing, ChevronRight, CircleCheck, ClipboardCheck, Download, FileText, Pause, Play, Radio } from 'lucide-react'
import { Modal } from '../../shared/ui/Modal'
import { SelectField } from '../../shared/ui/SelectField'
import { ShiftJournal, useWorkspaceDesk } from '../workspace/WorkspaceRecords'
import { errorText, fetchReport, request, saveFile } from '../../api/client'
import { dateText, reportLayouts, timeText, valueText } from '../../shared/format'
import type { ExportFormat } from '../../shared/types'
import type { Workspace } from '../../app/useWorkspace'
import './watch.css'

type Entry = {
  id: string; state: 'partial' | 'ok' | 'alert' | 'lost' | 'positive' | 'review' | 'reversed'; summary: string
  title: string; formats: ExportFormat[]; end: string
}
type ShiftEntry = Entry & {
  period: string; machine: string; day: string; shift: string; good: number | null; plan: number | null; alerts: string[]
  next_step: string; intervals: string[]; hours: number; received: number; product: string; mode: string
  model_review?: 'model' | 'tool' | 'unavailable'
}
type Review = Entry & { horizon: number; effects: (number | null)[] }
type Decision = {
  id: string; source: 'personal' | 'incident_actions'; name: string; date: string; count: number; reports: Review[]; machine?: string; control?: string
}
const metrics = { loss: 'Потери', output: 'План и выпуск', quality: 'Брак, шт.', rate: 'Доля брака, %', deviation: 'Отклонение, %' }
const kinds = { all: 'Все смены', day: 'Дневные', night: 'Ночные' }
type Rule = {
  id: string; name: string; enabled: boolean; machine: string; shift: keyof typeof kinds; metric: keyof typeof metrics
  formats: ExportFormat[]; gap_pct: number; defects_pct: number; stop_min: number; reports: ShiftEntry[]
}
type Inbox = {
  machines: string[]
  briefings: (Entry & {day: string; machine?: string; midnight_snapshot?: string | null})[]
  shifts: ShiftEntry[]; pairs: (Entry & {day: string})[]; templates: Rule[]; decisions: Decision[]
  checked: string | null; errors: number; interval: number
  model_review_enabled?: boolean
}
const tabs = { shifts: 'Отчёты смен', issues: 'Найденные проблемы', decisions: 'Проверка мер', templates: 'Регулярные отчёты' }
type Tab = keyof typeof tabs

export function Watch({ workspace, token }: { workspace: Workspace; token: string }) {
  const [data, setData] = useState<Inbox>()
  const [tab, setTab] = useState<Tab>()
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [filter, setFilter] = useState(false)
  const [machine, setMachine] = useState('')
  const generation = useRef(0)
  const { desk, error: deskError, refresh } = useWorkspaceDesk(token, tab === 'shifts' || tab === 'issues')
  async function load() {
    const current = ++generation.current
    try {
      const filter = machine && tab === 'shifts' ? '?machine=' + encodeURIComponent(machine) : ''
      const feed = await request<Inbox>('/api/watch' + filter, token)
      if (current === generation.current) setData(feed)
    } catch (e) {
      if (current === generation.current) setError(errorText(e))
    }
  }
  useEffect(() => {
    void load()
    const timer = setInterval(load, data?.checked ? 15000 : 2000)
    return () => { clearInterval(timer); generation.current++ }
  }, [token, workspace.report, !!data?.checked, machine, tab])
  const latest = desk?.latest[0]
  const currentShift = data?.shifts[0]
  const withoutImprovement = data?.decisions.filter(decision => decision.reports[0]?.state === 'lost').length ?? 0
  const ranked = (desk?.latest ?? [])
    .filter(row => row.received === row.hours && row.plan > 0 && row.good != null)
    .sort((a, b) => a.good / a.plan - b.good / b.plan || a.machine.localeCompare(b.machine))
    .slice(0, 3)
  const disabled = workspace.disabled || busy
  function select(next: Tab) {
    setTab(next)
    setMessage('')
    setError('')
    void load()
  }

  async function perform(task: () => Promise<void>) {
    setBusy(true)
    setError('')
    setMessage('')
    try {
      await task()
      await load()
    } catch (e) {
      setError(errorText(e))
    } finally { setBusy(false) }
  }
  async function open(id: string, title: string) {
    const result = await workspace.submit({ kind: 'archive', id, title })
    if (result) {
      setTab(undefined)
      window.scrollTo(0, 0)
    } else setError('Не удалось открыть выбранный отчёт. Обновите сессию.')
  }
  function files(row: Entry) {
    return <div className="watch-files">
      <button className="text-button" disabled={disabled} onClick={() => open(row.id, row.title)}>
        Открыть разбор <ArrowUpRight size={14} />
      </button>
      {row.formats.filter(ext => ext === 'xlsx' || ext === 'docx').map(ext => <button key={ext} className="text-button" disabled={disabled}
        onClick={() => perform(async () => saveFile(await fetchReport(row.id, ext, null, token),
          row.title + ' ' + valueText(row.end).replace(':', '-'), ext))}>
        <Download size={13} />{ext === 'xlsx' ? 'Excel' : 'Word'}
      </button>)}
    </div>
  }
  function addTemplate(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const form = e.currentTarget
    const f = new FormData(form)
    if (!f.get('machine')) return setError('Выберите станок для шаблона.')
    if (!f.getAll('formats').length) return setError('Выберите хотя бы один формат.')
    void perform(async () => {
      await request('/api/watch/templates', token, {
        name: f.get('name'), machine: f.get('machine'), shift: f.get('shift'), metric: f.get('metric'),
        formats: f.getAll('formats'), layout: f.get('layout'), custom: f.has('custom'),
        gap_pct: Number(f.get('gap_pct')), defects_pct: Number(f.get('defects_pct')), stop_min: Number(f.get('stop_min')),
      })
      form.reset()
      setMessage('Шаблон сохранён. Новые отчёты будут появляться после завершения подходящих смен.')
    })
  }
  return <>
    <section className="shell watch-strip" aria-label="Состояние автоконтроля">
      <button className="watch-overview" type="button" disabled={disabled} onClick={() => select('shifts')}>
        <span className="watch-overview-icon"><Radio size={18} aria-hidden="true" /></span>
        <span className="watch-overview-copy">
          <strong>Автоконтроль</strong>
          <small>{data?.errors ? 'Нужна проверка' : data?.checked ? timeText(data.checked) + ' МСК' : error ? 'Нет связи' : 'Подготовка…'}</small>
        </span>
      </button>
      {currentShift && <button className="watch-alert" data-alert={currentShift.alerts.length > 0}
        type="button" disabled={disabled} onClick={() => select('shifts')}>
        {currentShift.alerts.length ? <BellRing size={16} aria-hidden="true" /> : <CircleCheck size={16} aria-hidden="true" />}
        <span>{currentShift.alerts.join(' · ') || 'Смена в пределах порогов'}</span>
      </button>}
      <div className="watch-strip-actions">
        <button type="button" disabled={disabled} onClick={() => select('templates')}>
          <FileText size={16} aria-hidden="true" />
          <span className="watch-action-copy">Регулярные отчёты
            {!!data?.templates.length && <small>{data.templates.length} в расписании</small>}
          </span>
          <ChevronRight className="watch-action-arrow" size={14} aria-hidden="true" />
        </button>
        <button type="button" disabled={disabled} onClick={() => select('decisions')}>
          <ClipboardCheck size={16} aria-hidden="true" />
          <span className="watch-action-copy">Проверка мер
            {!!withoutImprovement && <small className="watch-action-warning">{withoutImprovement} без улучшения</small>}
          </span>
          <ChevronRight className="watch-action-arrow" size={14} aria-hidden="true" />
        </button>
      </div>
    </section>
    {tab && <Modal title="Автоконтроль смен" mode="drawer" onClose={() => setTab(undefined)} resetKey={tab}>
      <div className="watch-body">
        <div className="watch-tabs">{(Object.keys(tabs) as Tab[]).map(t =>
          <button key={t} aria-pressed={tab === t} onClick={() => select(t)}>{tabs[t]}</button>)}</div>
        <p className="watch-sub">Синтетические данные · МСК<br />
          {data?.checked ? 'Проверено ' + valueText(data.checked) + ' · Интервал ' + data.interval + ' с' : 'Подготовка отчётов…'}</p>
        {!!data?.errors && <p className="watch-bad">Есть незавершённые проверки. Агент повторит их автоматически.</p>}
        {error && <p role="alert" className="watch-bad">{error}</p>}
        {message && <p role="status" className="watch-note">{message}</p>}
        {tab === 'shifts' && data && <>
          {latest && <article>
            <h3>Последняя закрытая смена · {dateText(latest.day)} · {latest.shift === 'night' ? 'Ночь' : 'День'}</h3>
            <div className="watch-files">{ranked.map(row => <button key={row.id} disabled={disabled}
              title={valueText(row.good) + ' из ' + valueText(row.plan) + ' шт.'}
              onClick={() => open(row.id, row.period)}>
              {row.machine} {valueText(+(100 * row.good / row.plan).toFixed(2))}%
            </button>)}</div>
            {ranked.length === 0 && <p>Для сравнения выполнения плана нужны полные данные смены.</p>}
            <button type="button" disabled={disabled} onClick={() => {
              setTab(undefined)
              void workspace.ask('Подготовь меня к планёрке за ' + latest.day)
            }}>Сводка за день</button>
          </article>}
          <label className="watch-select">Станок в автоконтроле
            <SelectField label="Станок в автоконтроле" value={machine} onChange={setMachine} disabled={disabled}
              options={[{ value: '', label: 'Все станки' }, ...data.machines.map(code => ({ value: code, label: code }))]} />
          </label>
          {!!data.briefings?.length && <article>
            <h3>К планёрке · {dateText(data.briefings[0].day)}</h3>
            <p>{data.briefings[0].midnight_snapshot ? 'Сводка за день · обновление после 00:00 МСК' :
              'Сводка по закрытым сменам · подведение итогов в 00:00 МСК'}</p>
            <p>{data.briefings[0].summary}</p>
            {files(data.briefings[0])}
            {data.briefings.length > 1 && <details>
              <summary>Предыдущие сводки</summary>
              {data.briefings.slice(1).map(item => <section key={item.id}>
                <b>{dateText(item.day)}</b>
                <p>{item.summary}</p>
                {files(item)}
              </section>)}
            </details>}
          </article>}
          {!!data.pairs?.length && <details className="watch-pairs">
            <summary>Сравнение станков S-102 и S-103</summary>
            {data.pairs.map(row => <article key={row.id}>
              <div className="row-between">
                <h3>{dateText(row.day)}</h3>
                {row.state === 'reversed' && <b className="watch-bad">Лидер меняется</b>}
                {row.state === 'partial' && <b className="watch-bad">Неполная пара</b>}
              </div>
              <p>{row.summary}</p>
              {files(row)}
            </article>)}
          </details>}
          <div className="row-between"><h3>Отчёты за смену · {data.shifts.length}</h3>
            <label><input type="checkbox" checked={filter} onChange={e => setFilter(e.target.checked)} /> Только отклонения</label>
          </div>
          <p>Пороги по умолчанию — недовыпуск свыше 5%, брак свыше 3%, простой дольше 30 мин. Пропуски отмечаются всегда.</p>
          {data.shifts.filter(r => !filter || r.alerts.length).map(row => <article key={row.id}>
            <div className="row-between"><h3>{row.machine} · {valueText(row.period)}</h3>
              <span>{valueText(row.good)} из {valueText(row.plan)} шт. · {row.received}/{row.hours} ч</span>
            </div>
            {row.alerts.length > 0 ? <>
              <b className="watch-bad">{row.alerts.join(' · ')}</b>
              <p>{row.summary} {row.next_step}</p>
              {row.model_review && <p className="watch-note">
                {row.model_review === 'model' ? 'Ответ модели сохранён в разборе смены' :
                  row.model_review === 'tool' ? 'Модель выбрала проверку. В отчёте вывод инструмента' :
                    'Модель пока недоступна. В отчёте расчёт смены'}
              </p>}
              {data.model_review_enabled && !row.model_review && <p className="watch-note">
                Смена в очереди. Модель начнёт разбор, когда чат освободится.
              </p>}
              {!!row.intervals?.length && <details>
                <summary>Отклонения по минутам</summary>
                {row.intervals.map(line => <p key={line}>{line}</p>)}
              </details>}
            </> : <p className="watch-ok">В пределах порогов</p>}
            {files(row)}
          </article>)}
          {filter && data.checked && !data.shifts.some(s => s.alerts.length) && <p>Отклонений нет.</p>}
        </>}
        {tab === 'issues' && <>
          {deskError && <p role="alert">{deskError}</p>}
          <button type="button" onClick={refresh}>Обновить</button>
          {!desk && !deskError && <p role="status">Загружаем отклонения…</p>}
          {desk?.issues.length === 0 && <p>В архиве автоконтроля пока нет отклонений.</p>}
          {desk?.issues.map((row, i) => <article key={row.id + '_' + i}>
            <h3>{row.label} · {row.machine}</h3>
            <p>{row.product} · {valueText(row.period)}</p>
            <p>Смен с сигналом — {row.count}. {row.next_step}</p>
            <button type="button" disabled={disabled} onClick={() => open(row.id, row.period)}>Открыть разбор</button>
          </article>)}
        </>}
        {tab === 'templates' && <>
          <form onSubmit={addTemplate}>
            <h3>Настроить регулярный отчёт</h3>
            <label>Название<input name="name" required maxLength={60} placeholder="Утренняя сводка" /></label>
            <label className="watch-select">Станок для шаблона
              <SelectField name="machine" label="Станок для шаблона" defaultValue={machine || data?.machines[0]}
                options={(data?.machines ?? []).map(code => ({ value: code, label: code }))} disabled={disabled} />
            </label>
            <div className="watch-fields">
              <label className="watch-select">График
                <SelectField name="metric" label="График" disabled={disabled}
                  options={Object.entries(metrics).map(([value, label]) => ({ value, label }))} />
              </label>
              <label className="watch-select">Когда готовить
                <SelectField name="shift" label="Когда готовить" disabled={disabled}
                  options={Object.entries(kinds).map(([value, label]) => ({ value, label }))} />
              </label>
            </div>
            <div className="watch-fields">{[['gap_pct','Недовыпуск, %',5],['defects_pct','Брак, %',3],['stop_min','Простой, мин',30]].map(([k, label, v]) =>
              <label key={k}>{label}<input type="number" name={String(k)} min={0} required max={k === 'stop_min' ? 1440 : 100}
                step={k === 'stop_min' ? 1 : 0.1} defaultValue={v} /></label>)}</div>
            <p>Агент отметит превышения порогов и подготовит файлы после каждой подходящей смены.</p>
            <div className="watch-fields">
              <label><input type="checkbox" name="formats" value="xlsx" defaultChecked /> Excel</label>
              <label><input type="checkbox" name="formats" value="docx" defaultChecked /> Word</label>
            </div>
            <label className="watch-select">Документ
              <SelectField name="layout" label="Документ" options={reportLayouts} disabled={disabled} />
            </label>
            <div className="watch-fields">
              <label><input type="checkbox" name="custom" /> Сохранить загруженный бланк Word в профиле для этого шаблона</label>
              <button className="primary" disabled={disabled}>Сохранить настройки</button>
            </div>
          </form>
          <p>Настройки доступны в этом браузере для выбранного демосценария.</p>
          {data?.templates.map(t => <article key={t.id}>
            <div className="row-between"><h3>{t.name}</h3>
              <button className="text-button" disabled={disabled} onClick={() => perform(async () => {
                await request('/api/watch/templates/' + t.id + '/switch', token, { enabled: !t.enabled })
              })}>{t.enabled ? <Pause size={13}/> : <Play size={13}/>}{t.enabled ? 'Приостановить' : 'Возобновить'}</button>
            </div>
            <p>{t.machine} · {metrics[t.metric]} · {kinds[t.shift]} · {t.formats.filter(ext => ext === 'xlsx' || ext === 'docx').map(ext => ext === 'xlsx' ? 'Excel' : 'Word').join(', ')}<br />
              Недовыпуск &gt; {t.gap_pct}% · Брак &gt; {t.defects_pct}% · Простой &gt; {t.stop_min} мин</p>
            <form className="watch-run" onSubmit={e => {
              e.preventDefault()
              const item = data.shifts.find(s => s.id === new FormData(e.currentTarget).get('entry'))
              if (item) void perform(async () => {
                const r = await request<{report_id:string}>('/api/watch/templates/' + t.id + '/run', token,
                  {day: item.day, shift: item.shift})
                await open(r.report_id, t.name)
              })
            }}>
              <SelectField label={'Смена для ' + t.name} name="entry" placeholder="Нет смен" disabled={disabled}
                options={data.shifts.filter(s => s.machine === t.machine && (t.shift === 'all' || t.shift === s.shift))
                  .map(s => ({ value: s.id, label: valueText(s.period) }))} />
              <button className="secondary" disabled={disabled}>Применить</button>
            </form>
            {t.reports.map((r, i) => <details key={r.id} open={!i}>
              <summary>{valueText(r.period)} · {r.alerts.join(' · ') || 'В пределах порогов'}</summary>
              {files(r)}
            </details>)}
          </article>)}
        </>}
        {tab === 'decisions' && <>
          {data?.decisions.map(d => <article key={d.id}>
            <h3>{d.source === 'incident_actions' ? d.id + ' · ' : ''}{d.name}</h3>
            <p>{valueText(d.date)} · {d.source === 'personal' ? 'Личный журнал · сравнение с базой' : (d.machine ?? 'S-102') + ' · контроль ' + (d.control ?? 'S-103')}</p>
            {[3, 10].map(n => {
              const r = d.reports.find(r => r.horizon === n)
              return <section key={n}>
                <b>{n === 3 ? 'Через 3 смены' : 'Через 10 смен'}</b>
                {r ? <>
                  <p className={r.state === 'positive' ? 'watch-ok' : 'watch-bad'}>{r.summary}</p>
                  {files(r)}
                </> : <p>Собрано {Math.min(n, d.count)} из {n} смен</p>}
              </section>
            })}
          </article>)}
          <details>
            <summary>Журнал смен и мер</summary>
            <ShiftJournal token={token} open={open} disabled={disabled} onSaved={() => { void load() }} />
          </details>
        </>}
      </div>
    </Modal>}
  </>
}
