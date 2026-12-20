import { SelectField } from '../../shared/ui/SelectField'
import { useState, type FormEvent } from 'react'
import { ArrowDownUp, ArrowRight, TimerReset } from 'lucide-react'
import { columnName, periodText, toolName } from '../../shared/format'
import type { CalculationName, Engine, StoredResultTable } from '../../shared/types'
import type { Equipment } from '../../shared/scope'
import './calculations.css'

type Arguments = Record<string, unknown>
type Table = StoredResultTable
type Run = (args: Arguments) => void
type Props = {
  tables: Table[]
  engine: Engine
  equipment: Equipment
  busy: boolean
  onRun: (name: CalculationName, args: Arguments) => void
}

const methods = [
  ['get_production_metrics', 'Метрики выпуска'],
  ['compare_periods', 'Сравнение периодов'],
  ['calculate_table', 'Расчёт по таблице'],
  ['run_what_if_scenario', 'Сценарий простоя'],
  ['query_production_metrics', 'SQL по описанию'],
] as const

const operations = {
  summary: 'Сводка',
  sum: 'Сумма',
  avg: 'Среднее',
  min: 'Минимум',
  max: 'Максимум',
  ratio: 'Отношение',
  share: 'Доля, %',
  count: 'Количество строк',
}

const productionGroups: Record<string, string> = {
  shift: 'Смена', machine: 'Станок', line: 'Линия', workshop: 'Цех',
  defect_reason: 'Причина брака', order_status: 'Статус заказа',
}

const assumptions = [
  ['good_units_per_hour', 'Годный выпуск, шт/ч'],
  ['downstream_capacity_qty', 'Мощность следующего участка, шт'],
  ['remaining_demand_qty', 'Дополнительный спрос, шт'],
  ['margin_per_unit', 'Маржа, ₽/шт'],
  ['implementation_cost', 'Разовые затраты, ₽'],
] as const

function Submit({ label, disabled }: { label: string; disabled?: boolean }) {
  return <button type="submit" className="calc-submit" disabled={disabled}>{label}<ArrowRight size={16} /></button>
}

function CheckList({ options, selected, onChange, label = columnName }: {
  options: string[]
  selected: string[]
  onChange: (values: string[]) => void
  label?: (option: string) => string
}) {
  return (
    <div className="calc-checks">
      {options.map(key => (
        <label key={key} title={key}>
          <input
            type="checkbox"
            value={key}
            checked={selected.includes(key)}
            onChange={event => onChange(event.target.checked
              ? [...selected, key]
              : selected.filter(item => item !== key))}
          />
          {label(key)}
        </label>
      ))}
    </div>
  )
}

function ProductionMetrics({ run, equipment }: { run: Run; equipment: Equipment }) {
  const [range, setRange] = useState('last')
  const [groups, setGroups] = useState(['shift', 'machine'])
  const [start, setStart] = useState('2026-12-11T08:00')
  const [end, setEnd] = useState('2026-12-11T16:00')
  const badRange = range === 'time' && !!start && !!end && end <= start

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (badRange) return
    const data = new FormData(event.currentTarget)
    const args: Arguments = { group_by: groups, limit: Number(data.get('limit')) }
    for (const key of ['machine_code', 'shift_type', 'line_code', 'workshop_name', 'order_status', 'defect_reason', 'sort_by']) {
      const value = String(data.get(key) ?? '').trim()
      if (value) args[key] = value
    }
    if (args.sort_by) args.sort_order = data.get('sort_order')
    if (range === 'last') args.last_n_shifts = Number(data.get('last_n_shifts'))
    if (range === 'time') {
      args.start_at = start.slice(0, 16) + ':00'
      args.end_at = end.slice(0, 16) + ':00'
    }
    run(args)
  }

  return (
    <form onSubmit={submit}>
      <div className="calc-pair">
        <label>Станок
          <SelectField name="machine_code" label="Станок" defaultValue={equipment.machines[0]} options={[
            { value: '', label: 'Все станки' }, ...equipment.machines.map(value => ({ value, label: value })),
          ]} />
        </label>
        <label>Смена
          <SelectField label="Смена" name="shift_type" options={[
            { value: '', label: 'Все смены' }, { value: 'day', label: 'Дневная' }, { value: 'night', label: 'Ночная' },
          ]} />
        </label>
        <label>Период
          <SelectField label="Период" value={range} onChange={setRange} options={[
            { value: 'last', label: 'Последние смены' }, { value: 'time', label: 'Интервал времени' },
            { value: 'all', label: 'За всё время' },
          ]} />
        </label>
        {range === 'last' && (
          <label>Количество смен<input type="number" name="last_n_shifts" min={1} max={50} defaultValue={5} required /></label>
        )}
      </div>
      {range === 'time' && (
        <>
          <div className="calc-pair">
            <label>Начало, МСК
              <input type="datetime-local" value={start} onChange={event => setStart(event.target.value)} required />
            </label>
            <label>Конец, МСК (не включая)
              <input type="datetime-local" value={end} onChange={event => setEnd(event.target.value)} required />
            </label>
          </div>
          {badRange && <p role="alert">Конец интервала должен быть позже начала.</p>}
        </>
      )}
      <fieldset>
        <legend>Группировка</legend>
        <CheckList options={Object.keys(productionGroups)} selected={groups} onChange={setGroups} label={key => productionGroups[key]} />
        {!groups.length && <p>Результат за весь период в одной строке.</p>}
      </fieldset>
      <details>
        <summary>Фильтры и сортировка</summary>
        <div className="calc-pair">
          <label>Цех<input name="workshop_name" maxLength={128} placeholder="Все цеха" /></label>
          <label>Линия
            <SelectField name="line_code" label="Линия" options={[
              { value: '', label: 'Все линии' }, ...equipment.lines.map(value => ({ value, label: value })),
            ]} />
          </label>
          <label>Причина брака<input name="defect_reason" maxLength={128} placeholder="Все причины" /></label>
          <label>Статус заказа<input name="order_status" maxLength={64} placeholder="Все статусы" /></label>
          <label>Сортировать по
            <SelectField label="Сортировать по" name="sort_by" options={[
              { value: '', label: 'По умолчанию' },
              ...['actual_qty', 'planned_qty', 'defect_qty', 'defect_rate_pct', 'plan_deviation_pct',
                ...(groups.includes('shift') ? ['shift_name'] : []),
                ...(groups.includes('machine') ? ['machine_code'] : []),
              ].map(key => ({ value: key, label: columnName(key) })),
            ]} />
          </label>
          <label>Порядок
            <SelectField label="Порядок" name="sort_order" options={[
              { value: 'asc', label: 'По возрастанию' }, { value: 'desc', label: 'По убыванию' },
            ]} />
          </label>
          <label>Лимит строк<input name="limit" type="number" min={1} max={200} defaultValue={50} required /></label>
        </div>
      </details>
      <Submit label="Получить метрики" disabled={badRange} />
    </form>
  )
}

function tableLabel(table: Table) {
  const period = periodText(table.period)
  const machine = table.rows[0]?.machine_code ?? table.metadata.machine_code
  return [toolName(table.source_tool), period, typeof machine === 'string' ? machine : '', '№ ' + table.result_id.slice(-6)]
    .filter(Boolean).join(', ')
}

function TableSelector({ tables, selected, label, onSelect }: {
  tables: Table[]; selected?: Table; label: string; onSelect: (id: string) => void
}) {
  return (
    <label>{label}
      <SelectField label={label} placeholder="Выберите таблицу" value={selected?.result_id ?? ''} onChange={onSelect}
        options={tables.map(table => ({ value: table.result_id, label: tableLabel(table) }))} />
      {selected?.metadata.truncated === true && <span className="calc-warning">Исходная выборка усечена</span>}
    </label>
  )
}

function initialPair(tables: Table[]) {
  for (const tool of ['get_shift_hours', 'get_production_metrics', 'query_production_metrics']) {
    const latest = tables.find(table => table.source_tool === tool)
    if (!latest) continue
    const other = tables.find(table => table.source_tool === tool && table.period !== latest.period)
    if (!other) continue
    const start = (table: Table) => String(table.metadata.starts_at ?? table.period)
    return (start(latest) > start(other) ? [other, latest] : [latest, other]).map(table => table.result_id)
  }
  return initialTable(tables)
}

function initialTable(tables: Table[]) {
  const latest = tables.find(table =>
    ['get_shift_hours', 'get_production_metrics', 'query_production_metrics'].includes(table.source_tool)) ?? tables[0]
  return latest ? [latest.result_id] : []
}

function TableInputs({ first, second, run }: { first: Table; second?: Table; run: Run }) {
  const tables = second ? [first, second] : [first]
  const common = first.columns.filter(key => tables.every(table => table.columns.includes(key)))
  const numeric = common.filter(key => tables.every(table =>
    table.rows.every(row => row[key] == null || typeof row[key] === 'number')))
  const defaults = (second ? ['actual_qty'] : ['planned_qty', 'actual_qty', 'defect_qty']).filter(key => numeric.includes(key))
  const [metrics, setMetrics] = useState(defaults.length ? defaults : numeric.slice(0, 1))
  const [groups, setGroups] = useState<string[]>([])
  const [operation, setOperation] = useState('summary')
  const divide = operation === 'ratio' || operation === 'share'
  const aggregate = !divide && operation !== 'count'
  const dimensions = common.filter(key => !(aggregate && metrics.includes(key)) && tables.every(table =>
    table.rows.every(row => row[key] == null || typeof row[key] !== 'object')))
  const valid = operation === 'count' || (divide ? numeric.length > 0 : metrics.length > 0)

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!valid) return
    const data = new FormData(event.currentTarget)
    const args: Arguments = {
      result_ids: tables.map(table => table.result_id),
      group_by: groups.filter(key => dimensions.includes(key)),
    }
    if (second) args.metrics = metrics
    else {
      args.operation = operation
      if (aggregate) args.target_columns = metrics
      if (divide) {
        args.numerator_column = data.get('numerator_column')
        args.denominator_column = data.get('denominator_column')
      }
    }
    run(args)
  }

  return (
    <form onSubmit={submit}>
      {!second && (
        <label>Операция
          <SelectField label="Операция" value={operation} onChange={setOperation}
            options={Object.entries(operations).map(([value, label]) => ({ value, label }))} />
        </label>
      )}
      {aggregate && numeric.length > 0 && (
        <fieldset>
          <legend>{second ? 'Показатели для сравнения' : 'Числовые столбцы'}</legend>
          <CheckList options={numeric} selected={metrics} onChange={setMetrics} />
        </fieldset>
      )}
      {divide && numeric.length > 0 && (
        <>
          <div className="calc-pair">
            <label>Числитель
              <SelectField label="Числитель" name="numerator_column" defaultValue={numeric.includes('actual_qty') ? 'actual_qty' : numeric[0]}
                options={numeric.map(key => ({ value: key, label: columnName(key) }))} />
            </label>
            <label>Знаменатель
              <SelectField label="Знаменатель" name="denominator_column" defaultValue={numeric.includes('planned_qty') ? 'planned_qty' : numeric[1] ?? numeric[0]}
                options={numeric.map(key => ({ value: key, label: columnName(key) }))} />
            </label>
          </div>
          <p>Сначала значения в каждом столбце суммируются. При нулевом знаменателе результат не рассчитывается.</p>
        </>
      )}
      {!valid && <p role="alert">{numeric.length ? 'Выберите хотя бы один показатель.' :
        second ? 'Нет общих числовых столбцов. Выберите другие таблицы.' : 'Здесь можно только посчитать строки.'}</p>}
      {second && metrics.some(key => key.endsWith('_pct')) && (
        <p>Разница процентов выражается в п.п. Для неё нужна одна строка на каждую группу в обоих периодах.</p>
      )}
      {dimensions.length > 0 && (
        <details>
          <summary>Группировка по столбцам</summary>
          <CheckList options={dimensions} selected={groups} onChange={setGroups} />
        </details>
      )}
      <Submit label={second ? 'Сравнить периоды' : 'Рассчитать'} disabled={!valid} />
    </form>
  )
}

function TableCalculation({ tables, compare, run }: { tables: Table[]; compare: boolean; run: Run }) {
  const [[a, b], setPair] = useState(() => compare ? initialPair(tables) : initialTable(tables))
  const first = tables.find(table => table.result_id === a)
  const second = compare ? tables.find(table => table.result_id === b) : undefined
  if (!first) return <p>Сначала сформируйте отчёт за смену или запросите показатели выпуска.</p>
  return (
    <>
      <TableSelector tables={tables} label={compare ? 'Базовый период' : 'Исходная таблица'} selected={first}
        onSelect={id => setPair([id, id === b ? a : b])} />
      {compare && (
        <>
          <TableSelector tables={tables.filter(table => table.result_id !== a)} label="Сравниваемый период" selected={second}
            onSelect={id => setPair([a, id])} />
          {second ? (
            <button className="calc-swap" type="button" onClick={() => setPair([b, a])}>
              <ArrowDownUp size={15} />Поменять местами
            </button>
          ) : <p>Для сравнения нужны две разные таблицы. Получите ещё одну выборку в этой сессии.</p>}
        </>
      )}
      {(!compare || second) && <TableInputs key={[a, b].join('/')} first={first} second={second} run={run} />}
    </>
  )
}

function Scenario({ tables, run }: { tables: Table[]; run: Run }) {
  const available = tables.filter(table => table.source_tool === 'get_downtime_events'
    && !table.metadata.truncated && table.rows.some(row => row.ended_at))
  const [id, setId] = useState(available[0]?.result_id)
  const source = available.find(table => table.result_id === id)
  if (!source) return <p>Сначала сформируйте отчёт за смену с подтверждённым простоем. Нужен полный журнал с временем окончания события.</p>
  const values = source.metadata.assumptions as Arguments | undefined
  const machines = [...new Set(source.rows.flatMap(row =>
    row.ended_at && typeof row.machine_code === 'string' ? [row.machine_code] : []))]

  return (
    <>
      <TableSelector tables={available} selected={source} label="Журнал простоев" onSelect={setId} />
      <form key={id} onSubmit={event => {
        event.preventDefault()
        const data = new FormData(event.currentTarget)
        const args: Arguments = { result_ids: [id], delta_downtime_min: Number(data.get('minutes')) }
        if (machines.length) args.target_machine = data.get('machine')
        for (const [key] of assumptions) args[key] = data.get(key) === '' ? null : Number(data.get(key))
        run(args)
      }}>
        <div className="calc-pair">
          {machines.length > 0 && (
            <label>Станок<SelectField label="Станок" name="machine" options={machines.map(code => ({ value: code, label: code }))} /></label>
          )}
          <label>Вернуть, мин<input name="minutes" type="number" min={0} max={1440} step="any" defaultValue={60} required /></label>
          {assumptions.map(([key, name]) => (
            <label key={key}>{name}
              <input name={key} type="number" min={0} max={1e9} step="any" placeholder="Не задано"
                defaultValue={typeof values?.[key] === 'number' ? values[key] : ''} />
            </label>
          ))}
        </div>
        <button className="calc-swap" type="reset"><TimerReset size={15} />Сбросить параметры</button>
        <p>Расчёт учитывает самый длинный завершённый простой и предполагает наличие персонала и материалов. Оставьте поле пустым, если значение неизвестно.</p>
        <Submit label="Рассчитать сценарий" />
      </form>
    </>
  )
}

function SqlQuery({ run }: { run: Run }) {
  const [question, setQuestion] = useState('')
  return (
    <form onSubmit={event => {
      event.preventDefault()
      if (question.trim()) run({ question: question.trim() })
    }}>
      <label>Какие данные выбрать?
        <textarea maxLength={1000} required rows={4} value={question} onChange={event => setQuestion(event.target.value)}
          placeholder="Например, покажи три смены с наибольшей долей брака на S-102" />
      </label>
      <p>Модель составит SQL-запрос по описанию. До 1 000 символов.</p>
      <Submit label="Выполнить запрос" disabled={!question.trim()} />
    </form>
  )
}

export function Calculations({ tables, engine, equipment, busy, onRun }: Props) {
  const recent = tables.filter(table => table.rows.length).reverse()
  const [method, setMethod] = useState<CalculationName>(() =>
    initialPair(recent).length === 2 ? 'compare_periods' : 'get_production_metrics')
  const active = method === 'query_production_metrics' && engine === 'demo' ? 'get_production_metrics' : method
  const run: Run = args => { if (!busy) onRun(active, args) }

  return (
    <fieldset disabled={busy} className="calc-panel">
      <label>Вид расчёта
        <SelectField label="Вид расчёта" value={active} disabled={busy} onChange={value => setMethod(value as CalculationName)}
          options={methods.filter(([key]) => key !== 'query_production_metrics' || engine !== 'demo')
            .map(([value, label]) => ({ value, label }))} />
      </label>
      {active === 'get_production_metrics' && <ProductionMetrics run={run} equipment={equipment} />}
      {(active === 'calculate_table' || active === 'compare_periods') &&
        <TableCalculation key={active} compare={active === 'compare_periods'} tables={recent} run={run} />}
      {active === 'run_what_if_scenario' && <Scenario tables={recent} run={run} />}
      {active === 'query_production_metrics' && <SqlQuery run={run} />}
    </fieldset>
  )
}
