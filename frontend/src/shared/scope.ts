import { dateText } from './format.ts'
import type { Row, Shift } from './types'

export interface Equipment { machines: string[]; lines: string[] }

export function equipmentFromRows(rows: Row[]): Equipment {
  function codes(key: string) {
    return [...new Set(rows.flatMap(row => {
      const code = row[key]
      return typeof code === 'string' && code.trim() ? [code] : []
    }))].sort((a, b) => a.localeCompare(b, 'ru', { numeric: true }))
  }
  return { machines: codes('machine_code'), lines: codes('line_code') }
}

export function inputDate(iso: string) {
  const [year, month, day] = iso.split('-')
  return iso ? [day, month, year.startsWith('20') ? year.slice(2) : year].join('/') : ''
}

export function parseDate(raw: string) {
  const value = raw.trim()
  const iso = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value)
  const local = /^(\d{1,2})[./-](\d{1,2})[./-](\d{2}|\d{4})$/.exec(value)
    ?? /^(\d{2})(\d{2})(\d{2}|\d{4})$/.exec(value)
  if (!iso && !local) return ''
  const [year, month, day] = iso ? iso.slice(1) : local!.slice(1).reverse()
  const date = [year.length === 2 ? '20' + year : year, month.padStart(2, '0'), day.padStart(2, '0')].join('-')
  const stamp = new Date(date)
  return year !== '0000' && !Number.isNaN(stamp.getTime()) && stamp.toISOString().slice(0, 10) === date ? date : ''
}

export function shiftQuestion(shift: Shift, line: string) {
  const period = shift.shift_type === 'day' ? 'дневную' : 'ночную'
  const subject = line ? 'выпуск линии ' + line + ' по станкам' : 'план и выпуск ' + shift.machine_code
  return 'Покажи ' + subject + ' за ' + period + ' смену ' + dateText(shift.shift_date) + '.'
}

export function lineArguments(shift: Shift, line: string): Row {
  const start = shift.shift_type === 'day' ? '08' : '00'
  const end = shift.shift_type === 'day' ? '16' : '08'
  return {
    line_code: line, shift_type: shift.shift_type, group_by: ['shift', 'machine'],
    start_at: shift.shift_date + 'T' + start + ':00:00', end_at: shift.shift_date + 'T' + end + ':00:00',
    limit: 200,
  }
}

export function recentFirst(rows: Row[]) {
  const key = (row: Row) => {
    const date = String(row.shift_name).slice(0, 10)
    return date + (row.shift_type === 'day' || String(row.shift_name).endsWith(' День') ? '08' : '00')
  }
  return [...rows].sort((a, b) => key(b).localeCompare(key(a)))
}

export function queryDates(text: string) {
  return text.replace(/\b\d{1,2}[./]\d{1,2}[./](?:\d{4}|\d{2})\b/g, date => parseDate(date) || date)
}
