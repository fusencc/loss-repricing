import test from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'vite'
import { createRenderer, nextTick, ssrContextKey } from 'vue'
import { recordDepartments } from '../src/records-model.ts'
import { connectRecords } from '../src/records-live.ts'

test('live records receive persisted snapshots, report interruption and close the connection', () => {
  const original = globalThis.EventSource
  let source
  globalThis.EventSource = class {
    constructor(url) { this.url = url; this.closed = false; source = this }
    close() { this.closed = true }
  }
  try {
    const snapshots = []
    let errors = 0
    const close = connectRecords('department:Tiktok一部', data => snapshots.push(data), () => errors++)
    const url = new URL(source.url, 'http://localhost')
    assert.equal(url.pathname, '/api/records/stream')
    assert.equal(url.searchParams.get('department'), 'department:Tiktok一部')
    source.onmessage({ data: JSON.stringify({ items: [{ status: '待核验' }] }) })
    source.onmessage({ data: JSON.stringify({ items: [{ status: '已核验' }] }) })
    assert.deepEqual(snapshots.map(data => data.items[0].status), ['待核验', '已核验'])
    source.onerror()
    assert.equal(errors, 1)
    assert.equal(source.closed, false, 'native EventSource remains available for automatic reconnect')
    source.onmessage({ data: 'invalid json' })
    assert.equal(errors, 2)
    assert.equal(snapshots.length, 2)
    close()
    assert.equal(source.closed, true)
  } finally {
    globalThis.EventSource = original
  }
})

test('records page caches summaries and isolates late messages across switches and visibility changes', async t => {
  const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false }, appType: 'custom' })
  t.after(() => server.close())
  const { default: component } = await server.ssrLoadModule('/src/RecordsPage.vue')
  const document = Object.assign(new EventTarget(), { visibilityState: 'visible' })
  const preferences = new Map()
  const sources = []
  const originals = ['document', 'window', 'localStorage', 'fetch', 'EventSource'].map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  t.after(() => {
    for (const [name, descriptor] of originals) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    }
  })
  Object.assign(globalThis, {
    document,
    window: { location: { search: '' }, localStorage: { getItem: key => preferences.get(key), setItem: (key, val) => preferences.set(key, val) } },
    localStorage: { getItem: key => preferences.get(key), setItem: (key, val) => preferences.set(key, val) },
    fetch: async () => ({ ok: false }),
    EventSource: class {
      constructor(url) {
        this.department = new URL(url, 'http://localhost').searchParams.get('department')
        this.closed = false
        sources.push(this)
      }
      close() { this.closed = true }
      emit(data) { this.onmessage({ data: JSON.stringify(data) }) }
    },
  })
  // Mount the actual page setup/lifecycle; its template is covered separately from these stream events.
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  const app = renderer.createApp({ ...component, render: () => null }, { mode: 'demo' }).provide(ssrContextKey, {})
  const page = app.mount({}).$.setupState
  t.after(() => { if (app._instance) app.unmount() })
  const [first, fifth, twelfth] = recordDepartments.map(({ id }) => id)
  const item = name => ({ id: name, seller: { id: name, name }, status: '不调价' })
  const snapshot = (department, items = []) => ({ department, sellers: items.map(item => ({
    id: `seller:${item.id}`, name: item.id, assigned: true, total: 1, latestPriced: null,
    counts: { 已提价: 0, 待处理: 0, 不调价: 1 },
  })), total: items.length, updated_at: items.map(item => item.id).join(),
    counts: { 已提价: 0, 待处理: 0, 不调价: items.length }, today_total: items.length, today_sellers: items.length })
  const firstSaved = snapshot(first, [item('甲')])

  assert.deepEqual(sources.map(source => source.department), [first], 'only the current department opens a live connection')
  assert.equal(page.loading, true)
  assert.equal(page.refreshing, true)
  sources[0].emit(firstSaved)
  page.sellerQuery = '甲'
  page.selectedSeller = 'seller:甲'
  page.dialogOpen = true

  page.changeDepartment(fifth)
  assert.equal(sources[0].closed, true)
  assert.equal(page.data, null)
  assert.equal(page.loading, true)
  assert.equal(page.dialogOpen, false)
  assert.equal(page.selectedSeller, null)
  assert.equal(page.sellerQuery, '')
  sources[0].emit(snapshot(first, [item('迟到')]))
  sources[1].emit(firstSaved) // A current stream cannot write another department's frame.
  assert.equal(page.department, fifth)
  assert.equal(page.data, null)
  sources[1].onerror()
  assert.equal(page.loading, false)
  assert.match(page.error, /正在重新连接/)
  assert.equal(sources[1].closed, false, 'leave automatic reconnect to EventSource')
  const empty = snapshot(fifth)
  sources[1].emit(empty)

  page.changeDepartment(first)
  assert.deepEqual(page.data, firstSaved)
  assert.equal(page.loading, false)
  assert.equal(page.refreshing, true)
  sources[0].emit(snapshot(first, [item('同部门旧连接')]))
  sources[1].onerror()
  assert.equal(page.error, '')
  assert.deepEqual(page.data, firstSaved)
  const latest = snapshot(first, [item('甲'), item('乙')])
  sources[2].emit(latest)
  assert.equal(page.refreshing, false)
  sources[2].onerror()
  assert.match(page.error, /正在重新连接/)
  assert.deepEqual(page.data, latest)

  document.visibilityState = 'hidden'
  document.dispatchEvent(new Event('visibilitychange'))
  assert.equal(sources[2].closed, true)
  page.changeDepartment(fifth)
  assert.deepEqual(page.data, empty, 'an empty successful snapshot is still reusable')
  assert.equal(page.loading, false)
  assert.equal(page.refreshing, false)
  assert.equal(page.error, '')
  assert.equal(sources.length, 3, 'no new connection while hidden')
  document.visibilityState = 'visible'
  document.dispatchEvent(new Event('visibilitychange'))
  assert.equal(page.refreshing, true)
  assert.equal(sources[3].department, fifth)
  sources[2].emit(snapshot(first, [item('隐藏后迟到')]))
  sources[3].emit(snapshot(fifth, [item('丙')]))
  assert.equal(page.refreshing, false)
  assert.equal(page.data.sellers[0].name, '丙')
  assert.equal(preferences.get('loss-repricing:records-department'), fifth)
  assert.equal(preferences.has('loss-repricing:records-directory'), false, 'seller data stays in the current session')

  page.changeDepartment(first)
  assert.deepEqual(page.data, latest, 'store only the most recent success for each department')
  page.changeDepartment(twelfth)
  assert.equal(page.data, null)
  assert.equal(page.loading, true)
  assert.deepEqual(sources.map(source => source.department), [first, fifth, first, fifth, first, twelfth])
  assert.ok(sources.slice(0, -1).every(source => source.closed))

  const requests = []
  const detailRows = [{ id: 'older-success' }, { id: 'newer-pending' }]
  globalThis.fetch = async url => {
    const parsed = new URL(url, 'http://localhost')
    if (parsed.pathname !== '/api/records') return { ok: false }
    requests.push(parsed.searchParams)
    return { ok: true, json: async () => ({ items: detailRows }) }
  }
  sources.at(-1).emit(snapshot(twelfth)) // Establish the stream baseline before the detail read.
  const range = { start: '2026-11-24', end: '2026-11-25' }
  const detail = await page.sellerDetails('seller:甲', range)
  assert.deepEqual(detail, detailRows, 'details retain all rows, not only latest priced')
  assert.deepEqual(await page.sellerDetails('seller:甲', range), detailRows)
  assert.equal(requests.length, 1, 'repeat detail reads share the short cache')
  assert.deepEqual(Object.fromEntries(requests[0]), { view: 'seller', department: twelfth, seller: 'seller:甲', ...range })
  sources.at(-1).emit(snapshot(twelfth, [item('甲')]))
  await page.sellerDetails('seller:甲', range)
  assert.equal(requests.length, 2, 'new summary invalidates detail cache even without a newer timestamp')
  await page.sellerDetails('seller:甲', { start: range.end, end: range.end })
  assert.equal(requests.length, 3, 'a different date range fetches its own detail')
  assert.equal(requests[2].get('start'), range.end)
  page.changeDepartment(first)
  page.changeDepartment(twelfth)
  assert.equal(page.data.sellers[0].name, '甲')

  page.selectedSeller = 'seller:甲'
  page.logRange = range
  page.dialogOpen = true
  await nextTick()
  await page.loadDetails()
  assert.deepEqual(page.logItems, detailRows)
  let completeRefresh
  let refreshResponse
  globalThis.fetch = async () => refreshResponse ??= new Promise(resolve => { completeRefresh = resolve })
  sources.at(-1).emit(snapshot(twelfth, [item('甲')]))
  assert.equal(page.detailLoading, false, 'unchanged reconnect frame does not re-read details')
  sources.at(-1).emit({ ...snapshot(twelfth, [item('甲')]), updated_at: 'second revision' })
  assert.equal(page.detailLoading, true)
  assert.deepEqual(page.logItems, detailRows, 'refreshing the same seller/date keeps existing content visible')
  const refreshingDetails = page.loadDetails()
  completeRefresh({ ok: true, json: async () => ({ items: [{ id: 'updated' }] }) })
  await refreshingDetails
  assert.deepEqual(page.logItems, [{ id: 'updated' }])
  assert.equal(page.detailLoading, false)
  refreshResponse = undefined
  page.logRange = { start: '2026-12-01', end: '2026-12-01' }
  await nextTick()
  assert.deepEqual(page.logItems, [], 'changing dates never shows the previous range as current results')
  completeRefresh({ ok: true, json: async () => ({ items: [] }) })
  await page.loadDetails()
  app.unmount()
  assert.equal(sources.at(-1).closed, true)
  sources.at(-1).emit(snapshot(twelfth))
  document.dispatchEvent(new Event('visibilitychange'))
  assert.equal(page.data.sellers[0].name, '甲')
  assert.equal(sources.length, 8)
})
