import { test } from 'node:test'
import assert from 'node:assert/strict'
import { dateText, periodText, timeText, shiftColumn, signed, valueText } from '../src/shared/format.ts'
import { calculationResponse, documentIds, hourlyLoss, latest, rangeOnAxis, readShift } from '../src/shared/model.ts'

test('Время без смещения относится к Москве, время UTC переводится в МСК', () => {
  assert.equal(timeText('2026-12-11T10:15:00'), '10:15')
  assert.equal(timeText('2026-12-11T07:15:00Z'), '10:15')
  assert.equal(dateText('2026-12-10T22:30:00Z'), '11.12.2026')
  assert.equal(timeText('2026-12-11T00:00:00'), '00:00')
})

test('Пропуск, ноль, знаки прибыли и десятичная запятая', () => {
  assert.equal(valueText(null), '—')
  assert.equal(valueText(0), '0')
  assert.equal(valueText(1.64), '1,64')
  assert.equal(signed(-500), '−500')
  assert.match(signed(1000), /^\+1\s000$/)
})

test('Окно недовыпуска и простой занимают точную долю смены', () => {
  assert.deepEqual(rangeOnAxis('10:00', '12:00', '08:00', 480), { left: '25%', width: '25%' })
  const stop = rangeOnAxis('10:15', '11:20', '08:00', 480)
  assert.equal(stop.left, '28.125%')
  assert.ok(Math.abs(parseFloat(stop.width) * 4.8 - 65) < 1e-9)
  assert.equal(rangeOnAxis('07:00', '08:00', '08:00', 480), undefined)
  assert.equal(rangeOnAxis('12:15', '13:20', '08:00', 480).left, '53.125%')
})

test('Таблицы, пустой журнал и отдельные строки БД исключены из списка документов', () => {
  const source_ids = [
    'get_shift_hours_ab01', 'get_downtime_events_32fc', 'downtime_events:1', 'production_metrics',
    'production_metrics:seg_2', 'result-unknown', 'INC-2026-001', 'MAN-S102::sec02::01',
  ]
  const ids = documentIds({ source_ids, table_ids: ['result-unknown'], trace: [] }, [])
  assert.deepEqual(ids, ['INC-2026-001', 'MAN-S102::sec02::01'])
})

test('При запоздалом простое видны осмотр и дополнительная проверка качества', () => {
  const tables = [
    { source_tool: 'get_downtime_events', rows: [{ inspection_doc_id: 'inspection', machine_code: 'S-102' }] },
    { source_tool: 'diagnose_anomalies', rows: [{ overlap_min: 0 }] },
    { source_tool: 'diagnose_anomalies', rows: [{ overlap_min: 0, defect_qty: 96 }] },
  ]
  const ids = documentIds({
    source_ids: ['inspection'], dataset: 'late', table_ids: [], trace: [], data_origin: 'synthetic_demo',
  }, tables)
  assert.equal(ids.filter(id => id === 'inspection').length, 1)
  assert.ok(ids.some(id => id.startsWith('PB-DEFECT-001')))
  assert.equal(latest(tables, 'diagnose_anomalies').rows[0].defect_qty, 96)
})

test('Срез уточнения синхронизируется со сменой, которую вернул сервер', () => {
  assert.deepEqual(readShift([{
    source_tool: 'get_shift_hours', rows: [{ machine_code: 'S-102' }], period: '2026-12-10 Ночь',
  }]), { machine_code: 'S-102', shift_date: '2026-12-10', shift_type: 'night' })
})

test('Неполный расчёт даёт таблицу, неуспешный не запрашивает фиктивный result_id', () => {
  const result = status => calculationResponse({
    status, result_id: 't1', facts: [], notes: [],
  }, 'compare_periods', {}, 'missing', 'demo')
  assert.equal(result('incomplete').status, 'partial')
  assert.deepEqual(result('incomplete').table_ids, ['t1'])
  for (const status of ['no_data', 'failed', 'forbidden']) assert.deepEqual(result(status).table_ids, [])
})

test('Окно потерь пересекает полночь, пропуск в начале не смещает шкалу', () => {
  assert.deepEqual(rangeOnAxis('23:00', '01:00', '22:00', 480), { left: '12.5%', width: '25%' })
  assert.deepEqual(rangeOnAxis('01:00', '02:00', '22:00', 480), { left: '37.5%', width: '12.5%' })
  assert.deepEqual(rangeOnAxis('21:00', '23:00', '22:00', 480), { left: '0%', width: '12.5%' })
})

test('Общая шкала поддерживает убыток, прибыль, ноль и пропуски', async () => {
  const { barScale } = await import('../src/shared/model.ts')
  const mixed = barScale([{ values: [-500, null, 1500] }])
  assert.equal(mixed.zero, 25)
  assert.deepEqual(mixed.bar(-500), { left: '0%', width: '25%' })
  assert.deepEqual(mixed.bar(1500), { left: '25%', width: '75%' })
  assert.deepEqual(barScale([{ values: [null, 0] }]).bar(0), { left: '0%', width: '0%' })
})

test('Для общей смены дата остаётся в строках, тип указывается один раз', () => {
  const days = [{ shift_name: '2026-12-11 День' }, { shift_name: '2026-12-10 День' }]
  assert.deepEqual(shiftColumn(days), { heading: 'Дневная смена', cells: ['11.12.2026', '10.12.2026'] })
  assert.deepEqual(shiftColumn([days[0], days[0]], '2026-12-11 День'),
    { heading: 'Дата смены', cells: ['11.12.2026', '11.12.2026'] })
  assert.equal(shiftColumn([{ shift_name: '2026-12-11 Ночь' }]).heading, 'Ночная смена')
  assert.equal(days[0].shift_name, '2026-12-11 День')
})

test('Дату и тип разных смен отделяет косая черта, если нет отдельного столбца типа', () => {
  const rows = [{ shift_name: '2026-12-11 Ночь', shift_type: 'night' }, { shift_name: '2026-12-11 День', shift_type: 'day' }]
  assert.deepEqual(shiftColumn(rows), { heading: 'Смена', cells: ['11.12.2026 / Ночь', '11.12.2026 / День'] })
  assert.deepEqual(shiftColumn(rows, undefined, true), { heading: 'Дата смены', cells: ['11.12.2026', '11.12.2026'] })
  assert.equal(periodText('2026-12-11 Ночь → 2026-12-11 День'), '11.12.2026 / Ночь → 11.12.2026 / День')
  assert.equal(periodText('2026-12-11T08:00:00+03:00'), '11.12.2026 08:00')
  assert.deepEqual(shiftColumn([{ shift_name: 'Смена 1 (день)' }, { shift_name: null }]).cells, ['Смена 1 (день)', '—'])
  assert.equal(valueText('2026-12-11'), '11.12.2026')
})

test('Недовыпуск отмечен только от факта до плана в часах максимального отставания', () => {
  const row = { planned_qty: 125, actual_qty: 120 }
  for (let h = 0; h < 8; h++) assert.equal(hourlyLoss('00:00–08:00', '0' + h + ':00', row), 5)
  const window = '10:00–12:00'
  assert.equal(hourlyLoss(window, '10:00', { ...row, actual_qty: 0 }), 125)
  assert.equal(hourlyLoss(window, '11:00', { ...row, actual_qty: null }), 0)
  assert.equal(hourlyLoss(window, '11:00', { ...row, actual_qty: 130 }), 0)
  assert.equal(hourlyLoss(window, '12:00', row), 0)
  assert.equal(hourlyLoss(undefined, '12:00', row), 0)
})
