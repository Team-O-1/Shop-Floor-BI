import test from 'node:test'
import assert from 'node:assert/strict'
import { inputDate, parseDate, queryDates, equipmentFromRows, lineArguments, shiftQuestion, recentFirst } from '../src/shared/scope.ts'
import { defaultShift } from '../src/shared/model.ts'
import { loadEquipment, run } from '../src/api/client.ts'

test('Дату можно напечатать цифрами, через дробь или вставить в формате ISO', () => {
  for (const value of ['11/12/26', '111226', '11122026', '11.12.2026', '2026-12-11']) {
    assert.equal(parseDate(value), '2026-12-11')
  }
  assert.equal(parseDate('1/2/26'), '2026-02-01')
  assert.equal(inputDate('2026-12-11'), '11/12/26')
  assert.equal(inputDate('1999-07-09'), '09/07/1999')
  assert.equal(parseDate('29/02/24'), '2024-02-29')
  for (const value of ['29/02/26', '30/02/26', '31/04/26', '00/01/26', '12/13/26', '1/1/1', '01/01/0000', '']) {
    assert.equal(parseDate(value), '')
  }
})

test('При подготовке вопроса даты распознаются, код станка и часы не меняются', () => {
  assert.equal(queryDates('S-102 10.12.2026 и 11/12/26 с 08:00'), 'S-102 2026-12-10 и 2026-12-11 с 08:00')
  assert.match(shiftQuestion(defaultShift, ''), /S-102 за дневную смену 11.12.2026/)
  assert.match(shiftQuestion({ ...defaultShift, shift_type: 'night' }, 'L-A'), /линии L-A по станкам за ночную/)
})

test('Для линии передаётся правильный полуоткрытый интервал смены', () => {
  const day = lineArguments(defaultShift, 'L-A')
  assert.equal(day.line_code, 'L-A')
  assert.equal(day.start_at, '2026-12-11T08:00:00')
  assert.equal(day.end_at, '2026-12-11T16:00:00')
  assert.deepEqual(day.group_by, ['shift', 'machine'])
  const night = lineArguments({ ...defaultShift, shift_type: 'night' }, 'L-B')
  assert.equal(night.start_at, '2026-12-11T00:00:00')
  assert.equal(night.end_at, '2026-12-11T08:00:00')
  assert.ok(!('machine_code' in night))
})

test('Сводка показывает последнюю смену первой, порядок исходных данных не меняется', () => {
  const rows = ['2026-12-10 День', '2026-12-11 Ночь', '2026-12-11 День'].map(shift_name => ({ shift_name }))
  assert.deepEqual(recentFirst(rows), [rows[2], rows[1], rows[0]])
  assert.equal(rows[0].shift_name, '2026-12-10 День')
})

test('Коды оборудования загружаются из таблицы сессии без повторов и пустых значений', async t => {
  const token = 'session-token'
  const rows = [
    { line_code: 'L-A', machine_code: 'S-102' }, { line_code: 'L-A', machine_code: 'S-2' },
    { line_code: 'L-B', machine_code: 'S-102' }, { line_code: null }, { machine_code: '' },
  ]
  const expected = { machines: ['S-2', 'S-102'], lines: ['L-A', 'L-B'] }
  assert.deepEqual(equipmentFromRows(rows), expected)
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    assert.equal(options.headers.get('X-Session-Token'), token)
    if (path === '/api/calculations') {
      const calculation = JSON.parse(options.body)
      assert.equal(calculation.name, 'get_production_metrics')
      assert.deepEqual(calculation.arguments.group_by, ['line', 'machine'])
      return Response.json({ result_id: 'equipment', status: 'ok' })
    }
    assert.equal(path, '/api/tables/equipment')
    return Response.json({ rows })
  })
  assert.deepEqual(await loadEquipment({ session_token: token }), expected)
})

test('В истории остаётся исходный вопрос. В деморежиме парсер получает дату ISO', async t => {
  const questions = []
  const question = 'Дневная смена за 10/12/26'
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    assert.equal(path, '/api/query')
    questions.push(JSON.parse(options.body).question)
    return Response.json({ status: 'ok', table_ids: [], trace: [], source_ids: [] })
  })
  for (const engine of ['demo', 'ollama']) {
    const report = await run({ kind: 'query', question }, { session_token: 'token' }, engine, [])
    assert.equal(report.title, question)
  }
  assert.deepEqual(questions, ['Дневная смена за 2026-12-10', question])
})
