import { useState } from 'react'
import { Boxes, Clock3, Wallet } from 'lucide-react'
import { valueText } from '../../shared/format'
import type { ChartView, StoredResultTable } from '../../shared/types'

type View = 'orders' | 'choices' | 'deadline'
interface OrderControls {
  as_of: string
  order_code: string | null
  shift_date: string
  machine_code: string
  shift_type: 'day' | 'night'
  delay_min: number
  max_delay: number
  rate: number | null
  pace: number
  capacity: number
  use_stock: boolean
  use_reserve: boolean
  available: string[]
  baseline: number
  best_cost: number
  latest: string | null
  savings: number
  at_risk: number
  recommended: string
  wait_cost: number
  summaries: Record<View, string>
}

export function OrderPlanner({ main, charts, active, select, ask, disabled }: {
  main: StoredResultTable; charts: ChartView[]; active: number; select: (i: number) => void
  ask: (q: string) => void; disabled: boolean
}) {
  const c = main.metadata.order_controls as OrderControls
  const [stock, setStock] = useState(c.available.includes('Склад') && c.use_stock)
  const [reserve, setReserve] = useState(c.available.includes('Резерв') && c.use_reserve)
  const [delay, setDelay] = useState(String(c.delay_min))
  const [pace, setPace] = useState(c.rate == null ? '' : String(c.rate))
  const tabs = [
    { view: 'orders', key: 'on_time', Icon: Boxes, label: 'Под риском', value: valueText(c.at_risk) + ' шт.',
      detail: 'Штраф ' + valueText(c.baseline) + ' ₽' },
    { view: 'choices', key: 'total_cost', Icon: Wallet, label: 'Минимум затрат', value: valueText(c.best_cost) + ' ₽',
      detail: c.recommended + ' · экономия ' + valueText(c.savings) + ' ₽' },
    { view: 'deadline', key: 'wait_cost', Icon: Clock3, label: c.latest ? 'Решение до' : 'Без опозданий',
      value: c.latest ?? (c.at_risk ? 'Нет варианта' : 'Текущий план'),
      detail: 'Ожидание ' + c.delay_min + ' мин · +' + valueText(c.wait_cost) + ' ₽' },
  ] as const
  const index = (key: string) => charts.findIndex(chart => chart.keys.includes(key))
  const view = tabs.find(tab => index(tab.key) === active)?.view ?? 'orders'
  function recalculate() {
    const prompt = view === 'deadline' ? 'Цена ожидания' : 'Сравни варианты по заказам'
    const focus = c.order_code ? ' для ' + c.order_code : ''
    const shift = c.shift_type === 'night' ? 'ночная смена' : 'дневная смена'
    ask([prompt + focus + ' ' + c.machine_code + ' за ' + c.shift_date + ', ' + shift + ' на ' + c.as_of,
      stock ? 'со складом' : 'без склада', reserve ? 'с резервом' : 'без резерва',
      'ожидание ' + Number(delay) + ' минут', pace ? 'темп ' + Number(pace) + ' шт/ч' : 'темп по факту'].join(', '))
  }
  return <section className="order-plan" aria-label="Сценарии выполнения заказов">
    <div className="order-tabs">
      {tabs.map(({ key, Icon, label, value, detail }) => <button key={key} type="button"
        aria-pressed={active === index(key)} onClick={() => select(index(key))}>
        <span><Icon size={16}/>{label}</span>
        <strong>{value}</strong>
        <small>{detail}</small>
      </button>)}
    </div>
    <p aria-live="polite">{c.summaries[view].replace(/ (₽|шт\.|мин(?=\s|$))/gu, '\u00a0$1')}</p>
    <form onSubmit={e => { e.preventDefault(); recalculate() }}>
      <label>Темп, шт/ч
        <input type="number" min="0" max={c.capacity} value={pace} placeholder={'Авто ' + valueText(c.pace)}
          onChange={e => setPace(e.target.value)} disabled={disabled} />
      </label>
      <label>Ожидание, мин
        <input type="number" min="0" max={c.max_delay} value={delay} required
          onChange={e => setDelay(e.target.value)} disabled={disabled} />
      </label>
      <label><input type="checkbox" checked={stock} onChange={e => setStock(e.target.checked)}
        disabled={disabled || !c.available.includes('Склад')} />Склад</label>
      <label><input type="checkbox" checked={reserve} onChange={e => setReserve(e.target.checked)}
        disabled={disabled || !c.available.includes('Резерв')} />Резерв</label>
      <button className="primary" disabled={disabled}>Пересчитать в чате</button>
    </form>
  </section>
}
