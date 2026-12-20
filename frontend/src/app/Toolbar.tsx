import { useEffect, useRef, useState, type ReactNode, type RefObject } from 'react'
import { ArrowRight, ChevronDown, LoaderCircle, Paperclip, X } from 'lucide-react'
import { SelectField } from '../shared/ui/SelectField'
import { dateText } from '../shared/format'
import { engines } from '../shared/model'
import { inputDate, parseDate, shiftQuestion } from '../shared/scope'
import type { Dataset, Shift } from '../shared/types'
import type { Workspace } from './useWorkspace'

export const shiftText = (shift: Shift) => shift.machine_code + ', ' + dateText(shift.shift_date) +
  (shift.shift_type === 'day' ? ', дневная смена' : ', ночная смена')

function MoscowTime() {
  const [now, setNow] = useState(() => new Date())
  useEffect(() => {
    const timer = setInterval(() => setNow(new Date()), 10000)
    return () => clearInterval(timer)
  }, [])
  return <time dateTime={now.toISOString()} title="Московское время (UTC+3)">
    {now.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit', timeZone: 'Europe/Moscow' })} МСК
  </time>
}

function usePopup() {
  const [opened, setOpened] = useState(false)
  const area = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!opened) return
    const outside = (event: Event) => {
      if (!area.current?.contains(event.target as Node)) setOpened(false)
    }
    const escape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setOpened(false)
        area.current?.querySelector('button')?.focus()
      }
    }
    document.addEventListener('pointerdown', outside)
    document.addEventListener('focusin', outside)
    document.addEventListener('keydown', escape)
    return () => {
      document.removeEventListener('pointerdown', outside)
      document.removeEventListener('focusin', outside)
      document.removeEventListener('keydown', escape)
    }
  }, [opened])
  return { area, opened, setOpened }
}

export function Header({ state: s, history, savedReports, wordTemplate, children }: {
  state: Workspace; history: () => void; savedReports: () => void; wordTemplate: () => void; children?: ReactNode
}) {
  const { area, opened, setOpened } = usePopup()
  const online = s.connected && s.health
  const current = s.datasets.find(d => d.id === s.dataset)
  return <header className="topbar">
    <div className="shell topbar-main">
      <a className="brand" href="/" aria-label="Shop Floor BI, на главную" title="На главную"
        onClick={event => {
          if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
          event.preventDefault()
          setOpened(false)
          s.goHome()
        }}>
        <img src={`${import.meta.env.BASE_URL}mark.svg`} alt="" width="34" height="34" />Shop Floor BI
      </a>
      <div className="data-choice" title={current?.label}>
        <SelectField className="dataset" label="Демосценарии" triggerLabel="Демосценарии"
          disabled={!s.datasets.length || s.busy} value={s.dataset}
          options={s.datasets.map(item => ({ value: item.id, label: item.label }))}
          onChange={id => s.connect(id as Dataset, true)} />
      </div>
      <div className="service">
        {online && online.engine !== 'demo' && <span>{engines[online.engine]}</span>}
        {!online && <span role="status">{s.busy ? 'Подключение' : 'Нет связи'}</span>}
        {s.health && (s.health.timezone === 'Europe/Moscow' ? <MoscowTime /> : <span>{s.health.timezone}</span>)}
      </div>
      <div className="popup-anchor" ref={area}>
        <button type="button" className="menu-trigger" aria-expanded={opened}
          onClick={() => setOpened(!opened)}>Меню <ChevronDown size={16} /></button>
        {opened && <div className="popup app-menu" onClick={() => setOpened(false)}>
          <button type="button" disabled={s.busy} onClick={() => s.connect(s.dataset, true)}>Новая сессия</button>
          <button type="button" disabled={!s.reports.length || s.busy} onClick={history}>История запросов</button>
          <button type="button" disabled={!s.session || s.busy} onClick={savedReports}>Сохранённые отчёты</button>
          <button type="button" disabled={!s.session || s.busy} onClick={wordTemplate}>Бланк Word</button>
        </div>}
      </div>
    </div>
    {children && <div className="watch-area">{children}</div>}
  </header>
}

const examples = [
  'Проведи аудит за последние 14 дней',
  'Почему смена отстала от плана на S-102 и что изменится, если вернуть час работы?',
  'Покажи выпуск S-102 за последние пять смен',
  'Покажи загрузку всех станков в дневную смену',
  'Топ-3 станка по доле брака',
  'Сравни с прошлой неделей',
  'Только активные заказы',
  'Покажи план, выпуск, брак и простои по сменам и линиям',
  'Дневная смена за 10.12.2026',
  'Только ночные',
  'А если вернуть полчаса?',
]

type ToolbarProps = {
  state: Workspace
  input: RefObject<HTMLTextAreaElement | null>
  attachExcel: () => void
}

export function Toolbar({ state: s, input, attachExcel }: ToolbarProps) {
  const { area, opened, setOpened } = usePopup()
  const { shift, setShift, disabled, question, line, equipment } = s
  const [date, setDate] = useState(inputDate(shift.shift_date))
  const [touched, setTouched] = useState(false)
  const [automatic, setAutomatic] = useState(!s.report && !question)
  const dateField = useRef<HTMLInputElement>(null)
  const invalid = !parseDate(date)
  const options = [
    ...equipment.machines.map(code => ({ value: 'machine:' + code, label: 'Станок ' + code })),
    ...equipment.lines.map(code => ({ value: 'line:' + code, label: 'Линия ' + code })),
  ]
  const selected = line ? 'line:' + line : 'machine:' + shift.machine_code
  const available = options.some(o => o.value === selected)
  const generated = automatic && available && !invalid && !question
  const draft = generated ? shiftQuestion(shift, line) : question
  const clarification = s.report?.response.status === 'clarification'

  useEffect(() => {
    setDate(inputDate(shift.shift_date))
    setTouched(false)
  }, [s.report])
  useEffect(() => {
    if (s.report?.kind === 'query' || s.error) setAutomatic(false)
    else if (!s.report) setAutomatic(true)
  }, [s.report, s.error])
  function changeScope(next: Shift, selection = line) {
    if (!question.trim()) {
      s.setQuestion('')
      setAutomatic(true)
    }
    s.setLine(selection)
    setShift(next)
  }
  function submit() {
    if (disabled) return
    if (automatic && invalid) {
      setTouched(true)
      dateField.current?.focus()
    } else if (generated) void s.buildReport()
    else if (question.trim()) void s.ask(question)
  }
  const home = !s.report
  const submitButton = <button className="primary" type="submit" disabled={disabled || !draft.trim()}>
    {generated ? 'Сформировать отчёт' : 'Отправить запрос'} <ArrowRight size={18} aria-hidden="true" />
  </button>

  const request = (
    <form className={home ? 'ask-form' : 'ask-form card'} key="request" onSubmit={e => { e.preventDefault(); submit() }}>
      <div className="row-between">
        <h2><label htmlFor="question">{clarification ? 'Уточнение' : 'Запрос'}</label></h2>
        <div className="popup-anchor" ref={area}>
          <button type="button" className="plain-action" disabled={disabled}
            aria-expanded={opened} onClick={() => setOpened(!opened)}>Примеры <ChevronDown size={15} /></button>
          {opened && <div className="popup suggestions">
            {examples.map(text => <button type="button" key={text} onClick={() => {
              setOpened(false)
              setAutomatic(false)
              s.setQuestion(text)
              input.current?.focus()
            }}>{text}</button>)}
          </div>}
        </div>
      </div>
      <div className="question-field">
        <textarea id="question" aria-label="Вопрос по смене" ref={input} rows={3} value={draft} disabled={disabled}
          placeholder={clarification ? 'Дополните запрос…' : s.report ? 'Задайте следующий вопрос…' : 'Задайте вопрос о работе смены…'}
          maxLength={8000} onChange={e => { setAutomatic(false); s.setQuestion(e.target.value) }}
          onKeyDown={e => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              submit()
            }
          }} />
        <div className="question-actions">
          <div className="input-tools">
            <button type="button" className="attach-excel" disabled={!s.session || disabled} onClick={attachExcel}>
              <Paperclip size={15} aria-hidden="true" /> Прикрепить Excel
            </button>
            {draft.length > 7600 && <span>{draft.length} / 8 000</span>}
          </div>
          {home && submitButton}
        </div>
      </div>
      {!home && submitButton}
    </form>
  )

  const parameters = (
    <section className={home ? 'scope-form' : 'scope-form card'} key="parameters" aria-label="Параметры смены">
      {!home && <h2>Параметры смены</h2>}
      <div className="field">
        <span>Оборудование</span>
        <SelectField label="Станок или линия" value={selected} disabled={disabled} options={options}
          placeholder={s.busy ? 'Загрузка…' : 'Нет оборудования'}
          onChange={value => {
            const code = value.slice(value.indexOf(':') + 1)
            if (value.startsWith('line:')) changeScope(shift, code)
            else changeScope({ ...shift, machine_code: code }, '')
          }} />
      </div>
      <label className="field">
        <span>Дата</span>
        <input type="text" aria-label="Дата смены" ref={dateField} autoComplete="off" spellCheck={false}
          inputMode="numeric" placeholder="ДД/ММ/ГГ" disabled={disabled} maxLength={10}
          aria-invalid={touched && invalid} aria-describedby={touched && invalid ? 'date-error' : undefined}
          value={date} onChange={e => {
            const value = e.target.value
            setDate(value)
            setTouched(false)
            const iso = parseDate(value)
            if (iso) changeScope({ ...shift, shift_date: iso })
          }} onKeyDown={e => {
            if (e.key !== 'Enter') return
            e.preventDefault()
            if (invalid) setTouched(true)
            else if (generated) submit()
            else input.current?.focus()
          }} onBlur={() => {
            setTouched(true)
            const iso = parseDate(date)
            if (iso) setDate(inputDate(iso))
          }} />
        {touched && invalid && <span id="date-error" role="alert">Введите дату в формате ДД/ММ/ГГ.</span>}
      </label>
      <div className="field">
        <span>Смена</span>
        <SelectField label="Смена" value={shift.shift_type} disabled={disabled}
          options={[
            { value: 'day', label: 'Дневная', detail: '08:00–16:00' },
            { value: 'night', label: 'Ночная', detail: '00:00–08:00' },
          ]}
          onChange={value => changeScope({ ...shift, shift_type: value as Shift['shift_type'] })} />
      </div>
    </section>
  )

  return <aside className={home ? 'toolbar card' : 'toolbar'} aria-label="Запрос и параметры">
    {home ? parameters : request}
    {home ? request : parameters}
  </aside>
}

export function Feedback({ state: s }: { state: Workspace }) {
  const [seconds, setSeconds] = useState(0)
  useEffect(() => {
    setSeconds(0)
    if (!s.pending) return
    const start = Date.now()
    const timer = setInterval(() => setSeconds(Math.floor((Date.now() - start) / 1000)), 1000)
    return () => clearInterval(timer)
  }, [s.pending])
  useEffect(() => {
    if (!s.notice || s.pending) return
    const timer = setTimeout(() => s.setNotice(''), 5000)
    return () => clearTimeout(timer)
  }, [s.notice, s.pending, s.setNotice])
  const engine = s.health?.engine
  if (s.pending) return <div className="toast loading" role="status">
    <LoaderCircle className="spin" size={18} />
    <span>{s.pending === 'session' ? 'Подключение' : s.pending === 'query' ? 'Готовим ответ' : 'Готовим отчёт'} ({seconds} с)
      {engine && engine !== 'demo' && (s.pending === 'query' || s.pending === 'calculations') &&
        <small>{engines[engine]} может отвечать до {engine === 'ollama' ? '6 минут' : '2 минут'}</small>}
      {s.report && <small>На экране предыдущий результат.</small>}</span>
  </div>
  if (s.error) return <div className="toast warning" role="alert">
    <span>{s.error}{s.report && ' На экране предыдущий результат.'}</span>
    {!s.session ? <button type="button" className="text-button" onClick={() => s.connect(s.dataset)}>Подключиться</button>
      : <button type="button" className="icon-button" aria-label="Закрыть сообщение" onClick={() => s.setError('')}><X size={16} /></button>}
  </div>
  if (s.notice) return <div className="toast" role="status">
    <span>{s.notice}</span>
    <button type="button" className="icon-button" aria-label="Закрыть сообщение" onClick={() => s.setNotice('')}><X size={16} /></button>
  </div>
  return null
}
