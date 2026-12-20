import { useEffect, useRef, useState } from 'react'
import { ArrowUpRight } from 'lucide-react'
import { useWorkspace, type Workspace } from './useWorkspace'
import { Feedback, Header, shiftText, Toolbar } from './Toolbar'
import { Chart, ShiftMetrics } from '../features/investigation/Chart'
import { ScenarioPanel } from '../features/investigation/Scenario'
import { Evidence } from '../features/evidence/Evidence'
import { Analytics } from '../features/analytics/Analytics'
import { LossBalance } from '../features/investigation/LossBalance'
import { Watch } from '../features/watch/Watch'
import { AnswerText, EvidenceLinks, Facts, OtherResult, Status, Verdict, type Target } from '../features/evidence/Result'
import { Modal } from '../shared/ui/Modal'
import { engines, latest } from '../shared/model'
import { dateText } from '../shared/format'
import { Details } from '../features/analytics/Details'
import { ExcelImport, WordTemplate } from '../features/workspace/ReportFiles'
import { QueryProgress, SavedReports, ShiftJournal } from '../features/workspace/WorkspaceRecords'
import './home.css'

type Panel = Target | { kind: 'chart' | 'history' | 'saved' | 'excel' | 'word' | 'journal' }

function QuickQuestions({ state: s }: { state: Workspace }) {
  const machine = s.shift.machine_code
  if (s.line) return <section className="start">
    <h2>Быстрые вопросы о линии {s.line}</h2>
    <div className="starters">
      <button type="button" disabled={s.disabled} onClick={() => s.buildReport()}>
        <span>Какой выпуск на линии по станкам?</span><ArrowUpRight size={18} aria-hidden="true" />
      </button>
    </div>
  </section>
  const period = (s.shift.shift_type === 'day' ? 'дневную' : 'ночную') + ' смену ' + dateText(s.shift.shift_date)
  const examples = [
    { title: 'Почему смена отстала от плана?', text: 'Почему выпуск на ' + machine + ' за ' + period + ' отстал от плана?' },
    { title: 'Как менялся выпуск за пять смен?', text: 'Покажи выпуск ' + machine + ' за последние пять смен' },
    { title: 'Что даст сокращение простоя на час?', text: 'Что изменится, если вернуть час работы на ' + machine + ' за ' + period + '?' },
  ]
  return <section className="start">
    <h2>Быстрые вопросы</h2>
    <div className="starters">
      {examples.map(({ title, text }) =>
        <button key={text} type="button" disabled={s.disabled} onClick={() => s.ask(text)}>
          <span>{title}</span><ArrowUpRight size={18} aria-hidden="true" />
        </button>)}
    </div>
  </section>
}

export function App() {
  const s = useWorkspace()
  const [panel, setPanel] = useState<Panel>()
  const [savedVersion, setSavedVersion] = useState<{ report: string; version: string }>()
  const [wordTemplate, setWordTemplate] = useState<{ token: string; filename: string }>()
  const sessionToken = s.session?.session_token
  const wordFilename = wordTemplate?.token === sessionToken ? wordTemplate?.filename : undefined
  const input = useRef<HTMLTextAreaElement>(null)
  const results = useRef<HTMLDivElement>(null)
  const { report } = s
  const close = () => setPanel(undefined)
  async function openArchive(id: string, title: string) {
    close()
    await s.submit({ kind: 'archive', id, title })
  }
  const viewTable = (id: string, row?: number) => setPanel({ kind: 'tables', id, row })
  const primary = report?.tables.filter(t => report.response.table_ids.includes(t.result_id)) ?? []
  const hours = latest(primary, 'get_shift_hours')
  const diagnosis = latest(primary, 'diagnose_anomalies')
  const downtime = latest(primary, 'get_downtime_events')
  const scenario = latest(primary, 'run_what_if_scenario')
  const isShift = !!hours?.rows.length && !!report?.shift
  const chartProps = hours ? { hours, diagnosis, downtime, onTable: viewTable } : undefined
  const edited = !!report?.shift && (!!s.line || shiftText(report.shift) !== shiftText(s.shift))
  const clarifying = report?.response.status === 'clarification'
  const openEvidence = panel && ['facts', 'tables', 'sources', 'trace'].includes(panel.kind) ? panel as Target : undefined
  useEffect(() => { if (!s.session) close() }, [s.session])
  useEffect(() => {
    if (!report) { window.scrollTo(0, 0); return }
    if (clarifying) input.current?.focus({ preventScroll: true })
    const target = scenario
      ? results.current?.querySelector('.scenario') : results.current
    target?.scrollIntoView({ block: 'start' })
  }, [report, clarifying, scenario])

  return <>
    <Header state={s} history={() => setPanel({ kind: 'history' })}
      savedReports={() => setPanel({ kind: 'saved' })} wordTemplate={() => setPanel({ kind: 'word' })}>
      {s.session && <Watch key={s.session.session_token} workspace={s} token={s.session.session_token} />}
    </Header>
    <main className={'shell workspace' + (!report ? ' starting' : '')}>
      {!report && <h1>Анализ смены</h1>}
      <Toolbar state={s} input={input} key={s.session ? 'active' : 'connecting'}
        attachExcel={() => setPanel({ kind: 'excel' })} />
      <div className="main-column" ref={results} aria-busy={s.busy}>
        {sessionToken && <QueryProgress key={sessionToken} token={sessionToken} pending={s.pending === 'query'} />}
        {!report ? <QuickQuestions state={s} /> : isShift && chartProps && report.shift ? <>
          <article className="shift-report card">
            <div className="report-heading">
              <h1>{report.shift.shift_type === 'day' ? 'Дневная' : 'Ночная'} смена</h1>
              <span>{report.shift.machine_code}, {dateText(report.shift.shift_date)}</span>
              {report.response.status !== 'ok' && <Status status={report.response.status} />}
            </div>
            {edited && <p className="notice">Новые параметры применятся после отправки запроса.</p>}
            <ShiftMetrics tables={primary} onTable={viewTable} />
            {report.response.engine !== 'demo' && <Verdict report={report} diagnosis={diagnosis?.rows[0]} open={setPanel} />}
            <Chart {...chartProps} onExpand={() => setPanel({ kind: 'chart' })} />
            {report.response.engine === 'demo' && <Verdict report={report} diagnosis={diagnosis?.rows[0]} open={setPanel} />}
          </article>
          <LossBalance key={hours?.result_id} tables={primary} open={setPanel} ask={s.ask} disabled={s.disabled} />
          {(scenario || !!downtime?.rows.length) && <ScenarioPanel key={hours?.result_id + ':' + scenario?.result_id}
            table={scenario} downtime={downtime} busy={s.disabled || edited}
            onRun={scenario => s.investigate({ ...report.shift!, ...scenario })} onTable={viewTable} />}
        </> : <OtherResult report={report} open={setPanel} onClarify={() => input.current?.focus()} />}
        {report && <Details report={report} open={setPanel} s={s} />}
        {s.session && report && <Analytics key={report?.response.publication?.id} report={report}
          token={s.session.session_token} ask={s.ask} open={setPanel} disabled={s.disabled}
          custom={!!wordFilename}
          versionSaved={savedVersion?.report === report.response.publication?.id && !!savedVersion}
          onVersionSaved={(report, version) => setSavedVersion({ report, version })}
          openJournal={report?.shift ? () => setPanel({ kind: 'journal' }) : undefined} />}
      </div>
    </main>
    <Feedback state={s} />
    {sessionToken && panel?.kind === 'saved' && <Modal title="Сохранённые отчёты" mode="drawer" onClose={close}>
      <SavedReports token={sessionToken} open={openArchive} disabled={s.disabled}
        onRemoved={id => setSavedVersion(saved => saved?.version === id ? undefined : saved)} />
    </Modal>}
    {sessionToken && panel?.kind === 'excel' && <Modal title="Прикрепить Excel" mode="compact" onClose={close}>
      <ExcelImport token={sessionToken} s={s} close={close} />
    </Modal>}
    {sessionToken && panel?.kind === 'word' && <Modal title="Бланк Word" mode="drawer" onClose={close}>
      <WordTemplate token={sessionToken} filename={wordFilename}
        onTemplate={filename => setWordTemplate({ token: sessionToken, filename })} />
    </Modal>}
    {sessionToken && panel?.kind === 'journal' && report?.shift && <Modal title={'Журнал смены · ' + shiftText(report.shift)}
      mode="drawer" onClose={close}>
      <ShiftJournal token={sessionToken} shift={report.shift} open={openArchive} disabled={s.disabled} />
    </Modal>}
    {panel?.kind === 'history' && <Modal title="История запросов" mode="drawer" onClose={close}>
      {s.context && <p className="active-context">Контекст диалога — {shiftText(s.context)}</p>}
      <div className="history-list">{s.reports.map((item, i) => <details key={i} open={!i}>
        <summary>
          <span>{item.title}</span>
          <small>{item.shift && !item.calculation ? shiftText(item.shift) + ', ' : ''}{item.calculation && item.calculation !== 'query_production_metrics' ? 'Расчёт по данным' : engines[item.response.engine]}</small>
        </summary>
        <Status status={item.response.status} />
        <p><AnswerText text={item.response.text} /></p>
        {item.response.notes.map((n, index) => <p key={index}>{n}</p>)}
      </details>)}</div>
    </Modal>}
    {panel?.kind === 'chart' && chartProps && <Modal title={'График смены ' + shiftText(report!.shift!)} mode="large" onClose={close}>
      <Chart {...chartProps} />
    </Modal>}
    {openEvidence && report &&
      <Modal title="Данные отчёта" onClose={close} resetKey={JSON.stringify(openEvidence)}>
        <EvidenceLinks report={report} open={setPanel} selected={openEvidence.kind} />
        {openEvidence.kind === 'facts' ? <Facts report={report} open={setPanel} /> :
          <Evidence response={report.response} tables={report.tables} sources={report.sources}
            target={openEvidence} onOpen={setPanel} />}
      </Modal>}
  </>
}
