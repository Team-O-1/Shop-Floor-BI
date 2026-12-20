import { useState } from 'react'
import { FileSpreadsheet, FileText, GitCompare, Upload, type LucideIcon } from 'lucide-react'
import { errorText, request } from '../../api/client'
import type { Workspace } from '../../app/useWorkspace'
import { columnName, valueText } from '../../shared/format'
import { SelectField } from '../../shared/ui/SelectField'
import '../../shared/ui/studio.css'
import './report-dialogs.css'

type Preview = { filename: string; fingerprint: string; id: string; headers: string[]; columns: Record<string, number>; count: number; sample: string[] }
const inputs = ['machine_code', 'shift_date', 'shift_type', 'planned_qty', 'actual_qty', 'defect_qty',
  'downtime_min', 'staff', 'material', 'ordered_qty', 'repair_cost']

function FilePicker({ title, label, format, caption, icon: Icon, waiting, upload }: {
  title: string; label: string; format: string; caption: string; icon: LucideIcon
  waiting: boolean; upload: (file: File) => void
}) {
  return <label className="report-file-picker" aria-busy={waiting}>
    <span className="report-file-icon"><Icon size={22} aria-hidden="true" /></span>
    <span className="report-file-copy">
      <strong>{waiting ? 'Обрабатываем файл…' : title}</strong>
      <small>{caption}</small>
    </span>
    <Upload size={17} className="file-picker-upload" aria-hidden="true" />
    <input type="file" aria-label={label} accept={format} disabled={waiting} onChange={event => {
      const file = event.target.files?.[0]
      if (file) upload(file)
      event.target.value = ''
    }} />
  </label>
}

export function ExcelImport({ token, s, close }: { token: string; s: Workspace; close: () => void }) {
  const [preview, setPreview] = useState<Preview>()
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [waiting, setWaiting] = useState(false)
  const [count, setCount] = useState(0)
  async function upload(file: File) {
    setWaiting(true)
    setMessage('')
    setError('')
    setPreview(undefined)
    try {
      const result = await fetch('/api/imports/preview', {
        headers: { 'X-Session-Token': token }, body: file, method: 'POST', redirect: 'error',
      })
      const data = await result.json()
      if (!result.ok) return setError(String(data.detail ?? 'Не удалось прочитать файл'))
      try {
        const saved = localStorage.getItem('shopfloor.columns.'+data.fingerprint)
        if (saved) {
          data.columns = JSON.parse(saved)
          setMessage('Найдены настройки этой структуры. Проверьте столбцы перед подтверждением.')
        }
      } catch { setMessage('Проверьте соответствие столбцов') }
      setPreview({ ...data, filename: file.name })
    } catch (e) { setError(errorText(e)) } finally { setWaiting(false) }
  }
  async function apply(clear: boolean) {
    setWaiting(true)
    setMessage('')
    setError('')
    try {
      const data = await request<{ files: number }>('/api/imports/' + (clear ? 'clear' : 'confirm'), token,
        clear ? {} : { id: preview?.id, columns: preview?.columns })
      if (!clear && preview) {
        try { localStorage.setItem('shopfloor.columns.'+preview.fingerprint, JSON.stringify(preview.columns)) }
        catch { setMessage('Настройки доступны только в текущей сессии') }
      }
      setPreview(undefined)
      setCount(data.files)
      setMessage(clear ? 'Импорт очищен. Уже полученные ответы сохраняются в сессии.' : 'Файлов в сессии — ' + data.files)
    } catch (e) { setError(errorText(e)) } finally { setWaiting(false) }
  }
  return <div className="report-dialog-panel excel-import">
    <p className="report-dialog-intro">Сравните выпуск, брак или другие показатели из нескольких книг. Одна строка соответствует станку, дате и смене.</p>
    <FilePicker title="Выбрать книгу Excel" label="Добавить Excel" format=".xlsx"
      caption="XLSX · Один лист без формул · До 2 000 строк" icon={FileSpreadsheet} waiting={waiting}
      upload={file => { void upload(file) }} />
    {preview && <section className="report-mapping">
      <div className="report-mapping-heading">
        <h3>Сопоставление столбцов</h3>
        <span className="report-chip">Строк — {valueText(preview.count)}</span>
      </div>
      <p className="report-dialog-intro"><strong>{preview.filename}</strong> · Проверьте столбцы по первой записи.</p>
        <div className="desk-form">{inputs.map(k => <label key={k}>{columnName(k)}
          <SelectField label={columnName(k)} value={String(preview.columns[k] ?? '')} disabled={waiting}
            options={[{ value: '', label: 'Не использовать' }, ...preview.headers.map((value, i) => ({
              value: String(i), label: value + ' · ' + valueText(preview.sample[i]),
            }))]} onChange={value => {
              const columns = { ...preview.columns }
              if (value === '') delete columns[k]
              else columns[k] = Number(value)
              setPreview({ ...preview, columns })
            }} />
        </label>)}</div>
      <button type="button" className="primary" disabled={waiting} onClick={() => apply(false)}>Подтвердить соответствие</button>
    </section>}
    {error && <p className="report-feedback report-feedback-error" role="alert">{error}</p>}
    {message && <p className="report-feedback" role="status">{message}</p>}
    <div className="report-dialog-footer">
      <small>Файлы доступны в текущей сессии.</small>
      <div className="report-dialog-actions">
        <button type="button" className="report-subtle-button" disabled={waiting} onClick={() => apply(true)}>
          Очистить импорт
        </button>
        <button type="button" className="primary" disabled={s.disabled || waiting || !!preview}
          onClick={() => { close(); void s.ask('Сверь импорт') }}>
          <GitCompare size={16} aria-hidden="true" />Сверить файлы{count ? ' · ' + count : ''}
        </button>
      </div>
    </div>
  </div>
}

const wordFields = [
  ['title', 'Название отчёта'],
  ['period', 'Период и область расчёта'],
  ['summary', 'Выводы по данным'],
  ['method', 'Методика расчёта'],
  ['origin', 'Происхождение данных'],
]

export function WordTemplate({ token, filename, onTemplate }: {
  token: string; filename?: string; onTemplate: (filename: string) => void
}) {
  const [error, setError] = useState('')
  const [waiting, setWaiting] = useState(false)

  async function upload(file: File) {
    setWaiting(true)
    setError('')
    try {
      const result = await fetch('/api/report-template', {
        headers: { 'X-Session-Token': token }, body: file, method: 'POST', redirect: 'error',
      })
      const data = await result.json()
      if (!result.ok) {
        setError(String(data.detail ?? 'Не удалось прочитать файл'))
        return
      }
      onTemplate(file.name)
    } catch (e) {
      setError(errorText(e))
    } finally { setWaiting(false) }
  }

  return <div className="report-dialog-panel word-template">
    <p className="report-dialog-intro">Загрузите бланк цеха. При скачивании отчёта Word система заполнит поля и добавит расчёты с графиками.</p>
    <FilePicker title={filename ? 'Заменить бланк Word' : 'Выбрать бланк Word'} label="Загрузить шаблон Word"
      format=".docx" caption="DOCX · До 4 МБ" icon={FileText} waiting={waiting}
      upload={file => { void upload(file) }} />
    {error && <p className="report-feedback report-feedback-error" role="alert">{error}</p>}
    {filename && <div className="report-feedback" role="status">
      <strong>{filename}</strong><span>Бланк применяется к отчётам Word из чата в этой сессии.</span>
    </div>}
    <section className="report-template-fields">
      <h3>Поля бланка</h3>
      <p className="report-dialog-intro">Вставьте нужные поля в Word. Наберите каждое поле целиком в одном оформлении.</p>
      <dl>{wordFields.map(([key, description]) => <div key={key}>
        <dt><code>{'{{' + key + '}}'}</code></dt><dd>{description}</dd>
      </div>)}</dl>
    </section>
  </div>
}
