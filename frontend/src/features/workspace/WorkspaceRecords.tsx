import { useEffect, useState } from 'react'
import { FileText, Trash2 } from 'lucide-react'
import { errorText, request } from '../../api/client'
import { columnName, dateText, timeText, valueText } from '../../shared/format'
import type { Shift } from '../../shared/types'
import { SelectField } from '../../shared/ui/SelectField'
import '../../shared/ui/studio.css'
import './report-dialogs.css'

type Item = { id: string; period: string; machine: string; day: string; shift: string }
type Version = { id: string; period: string; created: string; title: string; values: Record<string, number> }
export type Desk = {
  latest: (Item & { good:number; plan:number; gap:number | null; received:number; hours:number; alerts:string[] })[]
  shifts: Item[]
  issues: (Item & { label: string; count: number; next_step: string; gap: number; product: string })[]
  notes: { id: string; shift: string; period: string; kind: string; text: string; person: string; due: string; checks: { id: string; title: string }[] }[]
  versions: Version[]
}

type Archive = (id: string, title: string) => void

export function useWorkspaceDesk(token: string, enabled: boolean) {
  const [desk, setDesk] = useState<Desk>()
  const [error, setError] = useState('')
  async function refresh() {
    try {
      const data = await request<Desk>('/api/workspace', token)
      setDesk(data)
      setError('')
      return data
    } catch (e) {
      setError(errorText(e))
    }
  }
  useEffect(() => {
    if (enabled) void refresh()
  }, [enabled, token])
  return { desk, error, refresh }
}

function savedAt(created: string) {
  const utc = created.replace(' ', 'T') + 'Z'
  return { utc, label: dateText(utc) + ' · ' + timeText(utc) + ' МСК' }
}

export function SavedReports({ token, open, disabled, onRemoved }: {
  token: string; open: Archive; disabled: boolean; onRemoved: (id: string) => void
}) {
  const { desk, error, refresh } = useWorkspaceDesk(token, true)
  const [confirmId, setConfirmId] = useState<string>()
  const [removed, setRemoved] = useState<string[]>([])
  const [deleting, setDeleting] = useState(false)
  const [deletionError, setDeletionError] = useState('')
  const versions = desk?.versions.filter(v => !removed.includes(v.id))

  async function remove(id: string) {
    setDeleting(true)
    setDeletionError('')
    try {
      await request('/api/workspace/versions/' + encodeURIComponent(id) + '/remove', token, {})
      setRemoved(ids => [...ids, id])
      setConfirmId(undefined)
      onRemoved(id)
    } catch (reason) { setDeletionError(errorText(reason)) } finally { setDeleting(false) }
  }

  return <section className="report-dialog-panel">
    {error && <div className="report-feedback report-feedback-error" role="alert">
      <p>{error}</p>
      <button type="button" className="report-subtle-button" onClick={refresh}>Повторить</button>
    </div>}
    {!desk && !error && <p className="report-dialog-intro" role="status">Загружаем отчёты…</p>}
    {versions?.length === 0 && <div className="saved-report-empty">
      <span className="report-file-icon"><FileText size={22} aria-hidden="true" /></span>
      <h3>Сохранённых отчётов пока нет</h3>
      <p className="report-dialog-intro">Нажмите «Сохранить отчёт» под ответом агента. Здесь появится версия с исходными таблицами.</p>
    </div>}
    {!!versions?.length && <ul className="saved-report-list">
      {versions.map((v, i) => {
        const previous = versions.slice(i+1).find(p => v.period === p.period && v.title === p.title)
        const comparable = Object.keys(v.values).filter(k => previous && k in previous.values)
        const timestamp = savedAt(v.created)
        return <li key={v.id} className="saved-report-card">
          <button type="button" className="saved-report-open" disabled={disabled || deleting}
            onClick={() => open('version-' + v.id, v.title)}>
            <span className="saved-report-icon saved-report-file"><FileText size={16} aria-hidden="true" /></span>
            <span className="saved-report-copy">
              <strong>{v.title}</strong>
              <span className="saved-report-meta">
                <span>{valueText(v.period)}</span>
                <time dateTime={timestamp.utc}>Сохранён {timestamp.label}</time>
              </span>
            </span>
          </button>
          <button type="button" className="saved-report-icon saved-report-delete" disabled={disabled || deleting}
            aria-label={'Удалить отчёт «' + v.title + '»'} title="Удалить из сохранённых"
            aria-expanded={confirmId === v.id} aria-controls={'remove-' + v.id} onClick={() => {
              setConfirmId(v.id)
              setDeletionError('')
            }}>
            <Trash2 size={16} aria-hidden="true" />
          </button>
          {confirmId === v.id && <div className="saved-report-confirm" id={'remove-' + v.id}>
            <p>Удалить «{v.title}» из сохранённых отчётов?</p>
            <div className="report-dialog-actions">
              <button type="button" className="report-subtle-button" disabled={deleting}
                onClick={() => setConfirmId(undefined)}>Отмена</button>
              <button type="button" className="saved-report-confirm-delete" disabled={deleting}
                onClick={() => remove(v.id)}>{deleting ? 'Удаляем…' : 'Удалить отчёт'}</button>
            </div>
            {deletionError && <p role="alert">{deletionError}</p>}
          </div>}
          {previous && comparable.length > 0 && <div className="saved-report-changes">
            <small>Изменения к версии от {savedAt(previous.created).label}</small>
            <div>{comparable.map(k => <span className="report-chip" key={k}>
              {columnName(k)} {valueText(v.values[k] - previous.values[k])}
            </span>)}</div>
          </div>}
        </li>
      })}
    </ul>}
  </section>
}

export function ShiftJournal({ token, open, disabled, shift, onSaved }: {
  token: string; open: Archive; disabled: boolean; shift?: Shift; onSaved?: () => void
}) {
  const { desk, error, refresh } = useWorkspaceDesk(token, true)
  const [kind, setKind] = useState(shift ? 'Комментарий' : 'Выполнено')
  const [selected, setSelected] = useState('')
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState('')
  const formShift = shift
    ? desk?.shifts.find(row => row.machine === shift.machine_code && row.day === shift.shift_date && row.shift === shift.shift_type)
    : undefined
  const notes = shift ? desk?.notes.filter(note => note.shift === formShift?.id) : desk?.notes
  return <section className="studio-inner">
    {error && <p role="alert">{error}</p>}
    {!desk && !error && <p role="status">Загружаем журнал…</p>}
    {desk && shift && !formShift && <p>Разбор этой смены ещё не появился в архиве автоконтроля.
      <button onClick={refresh}>Обновить</button></p>}
    {(formShift || !shift && !!desk?.shifts.length) && <form onSubmit={async e => {
      e.preventDefault()
      const form = e.currentTarget
      const data = Object.fromEntries(new FormData(form))
      setSaving(true)
      setMessage('')
      try {
        await request('/api/workspace/entries', token, data)
        form.reset()
        setMessage(kind === 'Выполнено' ? 'Мера поставлена на контроль через 3 и 10 смен.' : 'Запись сохранена.')
        await refresh()
        onSaved?.()
      } catch (err) { setMessage(errorText(err)) } finally { setSaving(false) }
    }}>
      {formShift && <input type="hidden" name="shift" value={formShift.id} />}
      <div className="desk-form">
        {!shift && <label>Смена
          <SelectField name="shift" label="Смена" placeholder="Выберите смену" value={selected}
            onChange={setSelected} disabled={saving || disabled}
            options={(desk?.shifts ?? []).map(v => ({ value: v.id, label: v.machine + ' · ' + valueText(v.period) }))} />
        </label>}
        <label>Тип
          <SelectField name="kind" label="Тип записи" value={kind} onChange={setKind} disabled={saving || disabled}
            options={['Комментарий', 'Гипотеза', 'Решение', 'Выполнено'].map(value => ({ value, label: value }))} />
        </label>
        <label>Ответственный<input name="person" maxLength={80}/></label>
        <label>Срок<input type="date" name="due"/></label>
      </div>
      <textarea name="text" required maxLength={kind === 'Выполнено' ? 60 : 500}
        aria-label="Описание записи" placeholder="Описание наблюдения или меры" />
      <button className="run" disabled={saving || disabled || (!shift && !selected)}>
        {kind === 'Выполнено' ? 'Подтверждаю выполнение и ставлю на контроль' : 'Сохранить запись'}
      </button>
    </form>}
    {message && <p role="status">{message}</p>}
    <div className="desk-list">{notes?.map(note => <article key={note.id}>
      <b>{note.kind} · {valueText(note.period)}</b><p>{note.text} · {note.person} {note.due}</p>
      {!shift && <button disabled={disabled} onClick={() => open(note.shift, note.period)}>Открыть смену</button>}
      {note.checks.map(v => <button key={v.id} disabled={disabled} onClick={() => open(v.id, v.title)}>{v.title}</button>)}
    </article>)}</div>
  </section>
}

export function QueryProgress({ token, pending }: { token: string; pending: boolean }) {
  const [steps, setSteps] = useState<string[]>([])
  useEffect(() => {
    setSteps([])
    if (!pending) return
    let active = true
    const id = setInterval(() => request<string[]>('/api/workspace/progress', token)
      .then(rows => { if (active) setSteps(rows) }).catch(() => undefined), 850)
    return () => { active = false; clearInterval(id) }
  }, [pending, token])
  return pending && steps.length > 0
    ? <p role="status">Выполнено этапов — {steps.length} · {steps.at(-1)}</p>
    : null
}
