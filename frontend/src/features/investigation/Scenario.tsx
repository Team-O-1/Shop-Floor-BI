import { useState, type FormEvent } from 'react'
import { ChevronDown, X } from 'lucide-react'
import type { Assumptions, Row, Scenario, StoredResultTable } from '../../shared/types'
import { signed, valueText } from '../../shared/format'
import { defaultScenario } from '../../shared/model'
import './scenario.css'

const fields: [keyof Assumptions, string][] = [
  ['good_units_per_hour', 'Годный выпуск, шт/ч'],
  ['downstream_capacity_qty', 'Мощность следующего участка, шт'],
  ['remaining_demand_qty', 'Дополнительный спрос, шт'],
  ['margin_per_unit', 'Маржа на изделие, ₽/шт'],
  ['implementation_cost', 'Разовые затраты, ₽'],
]
const amount = (v: unknown) => v == null
  ? <span className="unavailable">Не рассчитано</span>
  : <>{valueText(v)} <span className="unit">шт</span></>

export function ScenarioResult({ row, onOpen, changed }: { row: Row; onOpen: () => void; changed?: boolean }) {
  const profit = row.profit_delta
  const direction = typeof profit !== 'number' ? 'unknown' : profit === 0 ? 'neutral' : profit > 0 ? 'positive' : 'negative'
  const limiting = typeof row.limiting_factor === 'string' ? row.limiting_factor.split(/,\s*/) : []
  const factors = [
    { label: 'Потенциал станка', key: 'станок', value: row.potential_qty },
    { label: 'Следующий участок', key: 'следующий участок', value: row.downstream_capacity_qty },
    { label: 'Спрос', key: 'спрос', value: row.remaining_demand_qty },
  ]
  const maximum = Math.max(...factors.map(f => Number(f.value) || 0), 1)
  const clipped = Number(row.recovered_minutes) < Number(row.requested_minutes)
  return <>
    <div className="scenario-result">
      <div>
        <div className="row-between">
          <h3>Результат расчёта</h3>
          <button type="button" className="text-button" onClick={onOpen}>Таблица</button>
        </div>
        {changed && <p className="changed" role="status">Показан результат до изменения параметров.</p>}
        <p className={'time-result' + (clipped ? ' clipped' : '')}>
          Запрошено {valueText(row.requested_minutes)} мин, учтено {valueText(row.recovered_minutes)} мин
          {clipped && <b>Время ограничено длительностью простоя</b>}
        </p>
      </div>
      <button type="button" className={'profit ' + direction} onClick={onOpen} title="Открыть расчёт сценария">
        <span>Изменение операционной прибыли</span>
        <strong>{typeof profit === 'number' ? signed(profit) + ' ₽' : 'Не рассчитано'}</strong>
      </button>
      <dl className="shipments">
        <div><dt>Доп. отгрузка</dt><dd>{amount(row.shipped_qty)}</dd></div>
        <div><dt>Точка безубыточности</dt><dd>{amount(row.break_even_qty)}</dd></div>
      </dl>
    </div>
    <div className="scenario-limits">
      <h3>Ограничение — <span>{row.limiting_factor ? String(row.limiting_factor) : 'не определено'}</span></h3>
      <div className="factors">
        {factors.map(f => <div key={f.key} className={limiting.includes(f.key) ? 'limiting' : ''}>
          <div className="row-between"><span>{f.label}</span><b>{amount(f.value)}</b></div>
          <div className="factor-bar"><i style={{ width: (Number(f.value) || 0) / maximum * 100 + '%' }} /></div>
        </div>)}
      </div>
    </div>
  </>
}

type Props = {
  table?: StoredResultTable
  downtime?: StoredResultTable
  busy: boolean
  onRun: (scenario: Scenario) => void
  onTable: (id: string) => void
}

export function ScenarioPanel({ table, downtime, busy, onRun, onTable }: Props) {
  const result = table?.rows[0]
  const available = result?.available_minutes ?? downtime?.rows[0]?.duration_min
  const [open, setOpen] = useState(!!result)
  const [minutes, setMinutes] = useState(String(result?.requested_minutes ?? 60))
  const [values, setValues] = useState<Assumptions>(() => {
    const data: Assumptions = { ...defaultScenario }
    for (const [key] of fields) {
      const value = result?.[key]
      if (value === null || typeof value === 'number') data[key] = value
    }
    return data
  })
  const hasUnknowns = fields.some(([key]) => values[key] == null)
  const [expanded, setExpanded] = useState(hasUnknowns)
  const max = Math.min(1440, Math.max(120, Math.ceil(Number(minutes) / 120) * 120))
  const changed = result && (Number(minutes) !== result.requested_minutes ||
    fields.some(([key]) => values[key] !== result[key]))
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!busy && minutes.trim()) onRun({ ...values, recovery_minutes: Number(minutes) })
  }
  function setValue(field: keyof Assumptions, value: string) {
    setValues({ ...values, [field]: value === '' ? null : Number(value) })
  }
  function reset() {
    setValues(defaultScenario)
    setMinutes('60')
  }
  return <section className="card scenario">
    <h2>
      <button type="button" className="scenario-head" onClick={() => setOpen(!open)}
        aria-expanded={open} aria-controls="scenario-details">
        <span>Что если сократить простой?</span>
        {result && typeof result.profit_delta === 'number' && !open &&
          <span className="result-preview">{signed(result.profit_delta)} ₽</span>}
        <ChevronDown size={20} />
      </button>
    </h2>
    <div id="scenario-details" hidden={!open}>
      <form onSubmit={submit}>
        <fieldset disabled={busy}>
          <div className="row-between">
            <label htmlFor="recovery">Сократить простой на</label>
            <span className="minutes">
              <input id="recovery" type="number" min="0" max="1440" required step="any"
                value={minutes} title="От 0 до 1 440 минут" onChange={e => setMinutes(e.target.value)} />мин
            </span>
          </div>
          <input aria-label="Время возврата, мин" className="slider" type="range" min={0} max={max} step={1}
            style={{ backgroundSize: Math.min(100, Math.max(0, Number(minutes)) / max * 100) + '% 5px, 100% 5px' }}
            value={Number(minutes)} onChange={e => setMinutes(e.target.value)} />
          <div className="slider-ticks">
            {[0, 1, 2, 3, 4].map(n => <button type="button" key={n} onClick={() => setMinutes(String(n * max / 4))}>
              {n * max / 4}
            </button>)}
          </div>
          <div className="available">Подтверждённый простой <b>{available == null ? '—' : valueText(available) + ' мин'}</b></div>
          <button className="assumption-toggle" type="button" aria-expanded={expanded} disabled={fields.some(([key]) => {
              const n = values[key]
              return n != null && (n < 0 || n > 1e9)
            })} onClick={() => setExpanded(!expanded)}>
            Допущения расчёта
            {hasUnknowns && <span>Есть пропуски</span>}
            <ChevronDown size={16} />
          </button>
          <div hidden={!expanded} className="assumptions">
            {fields.map(([key, label]) => <div key={key}>
              <label htmlFor={key}>{label}</label>
              <input type="number" min={0} max={1e9} step="any" id={key} value={values[key] ?? ''}
                placeholder="Не задано" onChange={e => setValue(key, e.target.value)} />
              <button type="button" aria-label={'Очистить поле «' + label + '»'}
                title="Не задано" onClick={() => setValue(key, '')}><X size={14} /></button>
            </div>)}
            <button type="button" className="text-button" onClick={reset}>Сбросить параметры</button>
          </div>
          <button className="primary recalc" type="submit">{result ? 'Пересчитать' : 'Рассчитать эффект'}</button>
        </fieldset>
      </form>
      {result && table ?
        <ScenarioResult row={result} changed={changed} onOpen={() => onTable(table.result_id)} /> :
        <p className="no-scenario">{available == null ? 'Для оценки нужен подтверждённый простой за смену.' :
          'Укажите, сколько минут можно вернуть, чтобы оценить дополнительную отгрузку и прибыль.'}</p>}
      <p className="assumption-note">Оценка предполагает, что на участке достаточно сотрудников и материалов.</p>
    </div>
  </section>
}
