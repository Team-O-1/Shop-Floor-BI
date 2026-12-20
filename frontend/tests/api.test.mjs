import { test } from 'node:test'
import assert from 'node:assert/strict'
import { ApiError, run } from '../src/api/client.ts'
import { defaultShift } from '../src/shared/model.ts'

const session = { dataset: 'overlap', session_token: 'a'.repeat(32) }
const answer = { status: 'ok', text: '', facts: [], trace: [], source_ids: [], table_ids: [] }

test('Исследование без сценария не передаёт экономику, очистка маржи передаёт null', async t => {
  const inputs = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, '/api/investigations')
    assert.equal(options.method, 'POST')
    assert.equal(options.cache, 'no-store')
    assert.equal(options.headers.get('X-Session-Token'), session.session_token)
    inputs.push(JSON.parse(options.body))
    return Response.json(answer)
  })
  const scenario = { ...defaultShift, recovery_minutes: 90, margin_per_unit: null }
  for (const input of [defaultShift, scenario]) await run({ kind: 'investigations', input }, session, 'demo', [])
  assert.deepEqual(inputs, [defaultShift, scenario])
})

test('Вопрос и результат из той же сессии загружаются разными запросами', async t => {
  const calls = []
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    calls.push(path)
    assert.equal(options.headers.get('X-Session-Token'), session.session_token)
    if (path === '/api/query') {
      assert.deepEqual(JSON.parse(options.body), { question: 'Только ночные' })
      return Response.json({ ...answer, table_ids: ['t1'], source_ids: ['t1', 'production_metrics:seg_3'] })
    }
    return Response.json({ result_id: 't1', source_tool: 'get_production_metrics', rows: [], metadata: { truncated: true } })
  })
  const result = await run({ kind: 'query', question: 'Только ночные' }, session, 'demo', [])
  assert.deepEqual(calls, ['/api/query', '/api/tables/t1'])
  assert.match(result.warnings[0], /усечена/)
})

test('Истечение сессии при чтении вложенных данных передаётся обработчику сессии', async t => {
  t.mock.method(globalThis, 'fetch', async path => path === '/api/query'
    ? Response.json({ ...answer, table_ids: ['t1'] }) : new Response('', { status: 401 }))
  await assert.rejects(run({ kind: 'query', question: 'выпуск' }, session, 'demo', []),
    e => e instanceof ApiError && e.status === 401)
})

test('Загрузка результата расчёта не изменяет срез диалога и не теряет исходную таблицу', async t => {
  const previous = { result_id: 't0', source_tool: 'get_shift_hours', period: '2026-12-11 День',
    rows: [{ machine_code: 'S-102' }], metadata: {} }
  const next = { result_id: 't1', source_tool: 'calculate_table', rows: [{ actual_qty: 720 }], metadata: {} }
  const args = { operation: 'summary', result_ids: ['t0'] }
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    if (path === '/api/calculations') {
      assert.deepEqual(JSON.parse(options.body), { name: 'calculate_table', arguments: args })
      return Response.json({ result_id: 't1', status: 'ok', facts: [], notes: [] })
    }
    assert.equal(path, '/api/tables/t1')
    return Response.json(next)
  })
  const result = await run({ kind: 'calculations', name: 'calculate_table', args }, session, 'demo', [previous])
  assert.deepEqual(result.tables, [next, previous])
  assert.equal(result.shift, undefined)
})

test('Отчёт запрашивается с выбранным графиком и токеном в заголовке', async t => {
  const { fetchReport } = await import('../src/api/client.ts')
  const type = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, '/api/reports/report_a.xlsx?chart=2')
    assert.equal(options.cache, 'no-store')
    assert.equal(options.redirect, 'error')
    assert.equal(options.headers.get('X-Session-Token'), session.session_token)
    return new Response('office', { headers: { 'Content-Type': type } })
  })
  const file = await fetchReport('report_a', 'xlsx', 2, session.session_token)
  assert.equal(file.type, type)
  assert.equal(await file.text(), 'office')
})

test('При недоступности отчёта HTML не скачивается с расширением Word', async t => {
  const { fetchReport } = await import('../src/api/client.ts')
  t.mock.method(globalThis, 'fetch', async () => new Response('<html></html>'))
  await assert.rejects(fetchReport('report_a', 'docx', 0, session.session_token), ApiError)
})

test('Архив открывает таблицы в сессии и скачивает сохранённый Word без пересчёта', async t => {
  const { fetchReport } = await import('../src/api/client.ts')
  const type = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
  const calls = []
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    calls.push(path)
    assert.equal(options.headers.get('X-Session-Token'), session.session_token)
    assert.equal(options.cache, 'no-store')
    assert.equal(options.redirect, 'error')
    if (path.endsWith('/open')) {
      assert.equal(options.method, 'POST')
      return Response.json({ ...answer, table_ids: ['t1'] })
    }
    if (path.endsWith('t1')) return Response.json({ result_id: 't1', rows: [], metadata: {} })
    return new Response('snapshot', { headers: { 'Content-Type': type } })
  })
  const result = await run({ kind: 'archive', id: 'a1', title: 'Итоги' }, session, 'demo', [])
  assert.equal(result.title, 'Итоги')
  assert.equal(result.tables[0].result_id, 't1')
  const file = await fetchReport('a1', 'docx', null, session.session_token)
  assert.equal(await file.text(), 'snapshot')
  assert.deepEqual(calls, ['/api/watch/reports/a1/open', '/api/tables/t1', '/api/watch/files/a1.docx'])
})
