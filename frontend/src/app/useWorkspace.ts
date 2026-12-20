import { useEffect, useRef, useState } from 'react'
import { ApiError, bootstrap, errorText, loadEquipment, run, startSession, type Action } from '../api/client'
import { defaultShift } from '../shared/model'
import { lineArguments, shiftQuestion, type Equipment } from '../shared/scope'
import type { Dataset, InvestigationInput, DatasetResponse, HealthResponse, Report, SessionResponse, StoredResultTable } from '../shared/types'

type Pending = Action['kind'] | 'session' | null

export function useWorkspace() {
  const [health, setHealth] = useState<HealthResponse>()
  const [datasets, setDatasets] = useState<DatasetResponse[]>([])
  const [dataset, setDataset] = useState<Dataset>('overlap')
  const [session, setSession] = useState<SessionResponse>()
  const [pending, setPending] = useState<Pending>('session')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [question, setQuestion] = useState('')
  const [shift, setShift] = useState(defaultShift)
  const [line, setLine] = useState('')
  const [equipment, setEquipment] = useState<Equipment>({ machines: [], lines: [] })
  const [reports, setReports] = useState<Report[]>([])
  const [report, setReport] = useState<Report>()
  const [tables, setTables] = useState<StoredResultTable[]>([])
  const [connected, setConnected] = useState(false)
  const inProgress = useRef(false)

  function clearResults() {
    setReport(undefined)
    setReports([])
    setTables([])
    setSession(undefined)
  }
  function receive(report: Report, action: Action) {
    setReport(report)
    setReports(list => [report, ...list].slice(0, 30))
    setTables(current => {
      const ids = new Set(current.map(table => table.result_id))
      return [...current, ...report.tables.filter(t => !ids.has(t.result_id))]
    })
    if (action.kind === 'query' && report.response.status !== 'error') setQuestion('')
    if (action.kind !== 'calculations' && report.shift && ['ok', 'partial'].includes(report.response.status)) {
      setLine('')
      setShift(report.shift)
    }
    if (report.response.status === 'partial' && report.tables.some(t =>
      t.source_tool === 'get_shift_hours' && t.rows.some(row => row.actual_qty == null))) {
      setNotice('За часть смены нет данных. Итоги предварительные.')
    }
    setConnected(true)
  }

  function fail(reason: unknown) {
    if (!(reason instanceof ApiError) || [502, 504].includes(reason.status)) setConnected(false)
    setError(errorText(reason))
  }

  async function openSession(id: Dataset) {
    const active = await startSession(id)
    setSession(active)
    try {
      const options = await loadEquipment(active)
      setEquipment(options)
      if (options.machines.length && !options.machines.includes(defaultShift.machine_code)) {
        setShift(scope => ({ ...scope, machine_code: options.machines[0] }))
      }
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) throw error
      setEquipment({ machines: [], lines: [] })
      setError('Не удалось загрузить список оборудования. Можно задать вопрос текстом.')
    }
  }

  async function handleFailure(reason: unknown, id: Dataset) {
    if (!(reason instanceof ApiError && reason.status === 401)) {
      fail(reason)
      return
    }
    clearResults()
    setPending('session')
    setNotice('Срок сессии истёк. Предыдущие расчёты сброшены.')
    try {
      const [info, options] = await bootstrap()
      setHealth(info)
      setDatasets(options)
      await openSession(id)
      setConnected(true)
      setNotice('Сессия обновлена. Предыдущие расчёты сброшены. Повторите запрос в новой сессии.')
    } catch (error) {
      fail(error)
    }
  }

  async function connect(id: Dataset, reset = false) {
    if (inProgress.current) return
    inProgress.current = true
    setPending('session')
    setError('')
    setNotice('')
    clearResults()
    setDataset(id)
    setEquipment({ machines: [], lines: [] })
    setLine('')
    if (reset) setQuestion('')
    try {
      const [info, options] = await bootstrap()
      setConnected(true)
      setHealth(info)
      setDatasets(options)
      const scope = { ...defaultShift, shift_date: options.find(o => o.id === id)?.shift_date ?? defaultShift.shift_date }
      setShift(scope)
      await openSession(id)
      if (reset) setNotice('Создана новая сессия.')
    } catch (reason) {
      await handleFailure(reason, id)
    } finally {
      inProgress.current = false
      setPending(null)
    }
  }

  useEffect(() => { void connect('overlap') }, [])

  async function submit(action: Action) {
    if (inProgress.current || !session || !health) return
    inProgress.current = true
    setError('')
    setNotice('')
    setPending(action.kind)
    try {
      const report = await run(action, session, health.engine, tables)
      receive(report, action)
      return report
    } catch (reason) {
      await handleFailure(reason, dataset)
    } finally {
      setPending(null)
      inProgress.current = false
    }
  }

  function goHome() {
    setReport(undefined)
    setNotice('')
    if (session && connected) setError('')
    window.scrollTo(0, 0)
  }

  const context = reports.find(r => !r.calculation && r.shift && ['ok', 'partial'].includes(r.response.status))?.shift
  const busy = pending !== null
  const disabled = busy || !session
  const ask = (text: string) => {
    const q = text.trim()
    if (q && q.length <= 8000) {
      setQuestion(text)
      return submit({ kind: 'query', question: q })
    }
  }
  const investigate = (input: InvestigationInput) => submit({ kind: 'investigations', input: { ...input, machine_code: input.machine_code.trim() } })
  function buildReport() {
    return line ? submit({
      kind: 'calculations', name: 'get_production_metrics', args: lineArguments(shift, line),
      title: shiftQuestion(shift, line),
    }) : investigate(shift)
  }
  return {
    health, datasets, dataset, pending, connected, busy, disabled, session, report, reports, tables, context,
    error, notice, setNotice, setError, connect, goHome, submit, investigate, ask, question, setQuestion, shift, setShift,
    equipment, line, setLine, buildReport,
  }
}
export type Workspace = ReturnType<typeof useWorkspace>
