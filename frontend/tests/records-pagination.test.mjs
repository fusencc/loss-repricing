import test from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'vite'
import { createRenderer, nextTick, ssrContextKey } from 'vue'

async function mountPage(t) {
  const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false }, appType: 'custom' })
  t.after(() => server.close())
  const { default: component } = await server.ssrLoadModule('/src/RecordsPage.vue')
  const names = ['document', 'window', 'localStorage', 'fetch', 'EventSource', 'HTMLButtonElement']
  const originals = names.map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  let app
  t.after(() => {
    app?.unmount()
    for (const [name, descriptor] of originals) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    }
  })
  const reads = [], storage = { getItem: () => null, setItem() {} }
  class Button { focus() {} }
  const summaries = [], streams = [], idle = new Set()
  let source
  Object.assign(globalThis, {
    document: Object.assign(new EventTarget(), { visibilityState: 'visible' }),
    window: { location: { search: '' }, localStorage: storage,
      requestIdleCallback(cb) { idle.add(cb); return cb }, cancelIdleCallback(cb) { idle.delete(cb) } }, localStorage: storage,
    HTMLButtonElement: Button, EventSource: class { constructor(url) { source = this; streams.push(url) } close() {} },
    fetch: (url, options) => {
      if (url.startsWith('/api/records/summary')) return new Promise(resolve => summaries.push({ url: new URL(url, 'http://localhost'), options, resolve }))
      return new Promise(resolve => reads.push({ url: new URL(url, 'http://localhost'), resolve }))
    },
  })
  app = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
    .createApp({ ...component, render: () => null }, { mode: 'demo' }).provide(ssrContextKey, {})
  const page = app.mount({}).$.setupState
  const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); await nextTick() }
  const group = { id: 'seller:a', name: '甲', counts: {}, assigned: true, total: 26 }
  const open = (g = group) => page.openSeller(g, { currentTarget: new Button() })
  let version = 0
  const frame = (stamp = ++version) => source.onmessage({ data: JSON.stringify({ department: page.department, sellers: [group], updated_at: String(stamp) }) })
  const respond = (index, items, next, matched = 26, total = 26, counts = { 已提价: 3, 待处理: 20, 不调价: 3 }) => reads[index].resolve({ ok: true,
    json: async () => ({ items, total, counts: {}, display_counts: counts, matched_total: matched, next_offset: next }) })
  const runIdle = () => {
    assert.equal(idle.size, 1, 'only one background summary can be scheduled')
    const [cb] = idle; idle.delete(cb); cb()
  }
  return { page, group, open, frame, reads, flush, respond, summaries, streams, idle, runIdle }
}
const sample = n => Array.from({ length: n }, (_, i) => ({ id: `row-${i}`, key: { sku: `SKU-${i}` },
  status: i === n - 1 ? '不调价' : i % 2 ? '待处理' : '已提价' }))

test('seller dialog requests ten rows, appends only on demand, searches server range and exports unpaged', async t => {
  const { page, open, reads, flush, respond } = await mountPage(t)
  const rows = sample(26)
  open()
  await flush()
  assert.equal(reads[0].url.searchParams.get('limit'), '10')
  assert.equal(reads[0].url.searchParams.get('offset'), '0')
  assert.equal(reads[0].url.searchParams.get('start'), reads[0].url.searchParams.get('end'))
  respond(0, rows.slice(0, 10), 10)
  await flush()
  assert.equal(page.logItems.length, 10)
  assert.equal(reads.length, 1, 'no eager background read of remaining rows')
  assert.equal(page.detailTotal, 26)
  assert.equal(page.detailCounts['待处理'], 20)
  const more = page.loadDetails(true)
  await flush()
  assert.equal(reads[1].url.searchParams.get('offset'), '10')
  assert.equal(page.logItems.length, 10, 'append preserves visible first page while waiting')
  respond(1, rows.slice(10, 20), 20)
  await more
  assert.equal(page.logItems.length, 20)
  page.filterDetails('不调价', 'row-25')
  await flush()
  assert.equal(reads[2].url.searchParams.get('offset'), '0')
  assert.equal(reads[2].url.searchParams.get('keyword'), 'row-25')
  assert.equal(reads[2].url.searchParams.get('status'), '不调价')
  respond(2, [rows[25]], null, 1)
  await flush()
  assert.deepEqual(page.logItems, [rows[25]])
  assert.equal(page.detailTotal, 26)
  assert.equal(page.detailMatchedTotal, 1)
  const exportRead = page.sellerDetails('seller:a', page.logRange)
  await flush()
  for (const key of ['limit', 'offset', 'status', 'keyword']) assert.equal(reads[3].url.searchParams.has(key), false)
  respond(3, rows, null)
  assert.equal((await exportRead).length, 26)
  const stale = page.loadDetails(true)
  await stale
  assert.equal(reads.length, 4, 'exhausted page issues no request')
})

test('eight complete rows: focus, open and initial stream frame share one read; filters and export are local', async t => {
  const { page, group, open, frame, reads, flush, respond } = await mountPage(t)
  const rows = sample(8)
  rows[0].execution = { state: 'failed' }
  rows[1].execution = { state: 'accepted' }
  rows[7].shop_name = '样例 Shop'
  page.prefetchSeller(group)
  open(); await flush(); frame(); await flush()
  respond(0, rows, null, 8, 8, { 已提价: 4, 待处理: 3, 不调价: 1 }); await flush()
  for (const [state, keyword, expected] of [['已提价', '', [1, 2, 4, 6]], ['待处理', '', [0, 3, 5]],
    ['不调价', ' sHop ', [7]], ['待处理', 'NO-MATCH', []], ['待处理', ' no-match ', []], ['全部', '', [0,1,2,3,4,5,6,7]]]) {
    page.filterDetails(state, keyword); await flush()
    assert.deepEqual(page.logItems.map(i => i.id), expected.map(i => `row-${i}`))
    assert.equal(page.detailLoading, false)
    assert.equal(page.detailMatchedTotal, expected.length)
    assert.equal(page.detailTotal, 8)
  }
  assert.deepEqual(await page.sellerDetails(group.id, page.logRange), rows)
  assert.equal(reads.length, 1)
  page.filterDetails('不调价', ''); await flush(); frame(); await flush()
  assert.equal(reads[1].url.searchParams.get('status'), '全部', 'refresh the shared complete source')
  reads[1].resolve({ ok: false }); await flush()
  assert.equal(page.detailHasLoaded, true); assert.match(page.detailError, /保留/)
  assert.deepEqual(page.logItems, [rows[7]])
})

test('other departments warm serially at idle, yield to sellers and never replace live snapshots', async t => {
  const { page, group, open, frame, reads, flush, respond, summaries, streams, idle, runIdle } = await mountPage(t)
  const [a, b, c] = page.departments.map(entry => entry.id)
  const answer = (i, department, name) => summaries[i].resolve({ ok: true, json: async () => ({ department, sellers: [{ ...group, name }] }) })
  assert.equal(idle.size, 0)
  assert.equal(summaries.length, 0, 'no duplicate directory GET on first paint')
  frame(); await flush()
  assert.equal(page.data.department, a)
  assert.equal(summaries.length, 0, 'the baseline frame does not start a competing fetch')
  runIdle()
  assert.deepEqual(Object.fromEntries(summaries[0].url.searchParams), { department: b })
  assert.equal(idle.size, 0, 'wait for completion before scheduling the next department')
  page.prefetchSeller(group); await flush()
  assert.equal(summaries[0].options.signal.aborted, true, 'focus alone preempts an in-flight summary')
  answer(0, b, '过期摘要'); await flush()
  assert.equal(idle.size, 0, 'seller first page has priority until it resolves')
  respond(0, [], null, 0, 0); await flush()
  runIdle(); answer(1, b, '缓存姓名'); await flush()
  assert.equal(page.data.department, a)
  runIdle()
  assert.equal(summaries[2].url.searchParams.get('department'), c)
  assert.equal(streams.length, 1, 'background work reads summaries only')
  page.changeDepartment(b)
  assert.equal(page.groups[0].name, '缓存姓名', 'first switch displays the prefetched snapshot immediately')
  page.prefetchSeller(group); open(); await flush(); frame(); await flush()
  assert.equal(reads.length, 2, 'opening from the prefetched snapshot shares focus, click and first frame')
  assert.equal(idle.size, 0)
  assert.equal(summaries[2].options.signal.aborted, true)
  respond(1, [], null, 0, 0); await flush()
  page.changeDepartment(c); await flush()
  assert.equal(page.data, null)
  assert.equal(idle.size, 0, 'switch cancels the old pending idle callback')
  frame(); await flush(); answer(2, c, '切换后迟到'); await flush()
  assert.equal(page.groups[0].name, group.name)
  page.changeDepartment(a); page.changeDepartment(c)
  assert.equal(page.groups[0].name, group.name, 'a late response cannot pollute a visited department cache')
  assert.equal(summaries.length, 3)
  assert.equal(streams.length, 5, 'only user selections opened live connections')
})

test('partial lists reuse visited views, ignore late filter responses, then filter locally across all three pages', async t => {
  const { page, open, reads, flush, respond } = await mountPage(t)
  const rows = sample(26)
  open(); await flush(); respond(0, rows.slice(0,10), 10); await flush()
  page.filterDetails('不调价', 'sku-25'); await flush()
  page.filterDetails('已提价', 'sku-24'); await flush()
  respond(2, [rows[24]], null, 1); await flush()
  respond(1, [rows[25]], null, 1); await flush()
  assert.deepEqual(page.logItems, [rows[24]])
  page.filterDetails('不调价', 'SKU-25'); await flush(); assert.deepEqual(page.logItems, [rows[25]])
  page.filterDetails('全部', ''); await flush(); assert.equal(page.logItems.length, 10)
  assert.equal(reads.length, 3)
  const read = page.loadDetails(true); await page.loadDetails(true)
  assert.equal(reads.length, 4, 'two near-bottom events share one request')
  respond(3, rows.slice(10,20), 20); await read
  const last = page.loadDetails(true); respond(4, rows.slice(20), null); await last
  page.filterDetails('全部', 'sku-23'); await flush(); assert.deepEqual(page.logItems, [rows[23]])
  page.filterDetails('待处理', ''); await flush(); assert.equal(page.detailMatchedTotal, 12)
  assert.equal(page.logItems.length, 10); await page.loadDetails(true); assert.equal(page.logItems.length, 12)
  page.filterDetails('全部', ''); await flush(); assert.deepEqual(page.logItems, rows)
  assert.equal(reads.length, 5, 'no more server reads once the unfiltered set is complete')
})

test('a late seller response and a failed filter cannot show unrelated rows or reset the new selection', async t => {
  const { page, open, reads, flush, respond } = await mountPage(t)
  const rows = sample(26)
  open(); await flush()
  open({ id: 'seller:b', name: '乙' }); await flush()
  respond(1, rows.slice(0, 10), 10); await flush()
  respond(0, [{ id: 'seller-a-only' }], null, 1, 1); await flush()
  assert.deepEqual(page.logItems, rows.slice(0, 10))
  page.filterDetails('全部', 'sku-25'); await flush()
  assert.equal(page.detailKeyword, 'sku-25')
  assert.deepEqual(page.logItems, [], 'the preceding ten rows must not appear under an unmatched new keyword')
  assert.equal(page.detailTotal, 26)
  reads[2].resolve({ ok: false }); await flush()
  assert.match(page.detailError, /读取未成功/)
  assert.deepEqual(page.logItems, [])
  const retry = page.loadDetails(page.retryAppend)
  respond(3, [rows[25]], null, 1); await retry
  assert.deepEqual(page.logItems, [rows[25]])
  assert.equal(page.detailError, '')
})

test('live update during append preserves the requested prefix and late rows cannot overwrite the refreshed view', async t => {
  const { page, open, frame, reads, flush, respond } = await mountPage(t)
  const rows = sample(26), updated = [{ ...rows[0], id: 'new' }, ...rows.slice(1)]
  frame(); open(); await flush(); respond(0, rows.slice(0,10), 10); await flush()
  const old = page.loadDetails(true); frame(); await flush()
  assert.equal(reads[2].url.searchParams.get('offset'), '0'); assert.equal(reads[2].url.searchParams.get('limit'), '20')
  respond(2, updated.slice(0,20), 20); await flush(); respond(1, rows.slice(10,20), 20); await old
  assert.deepEqual(page.logItems, updated.slice(0,20))
  const more = page.loadDetails(true); respond(3, updated.slice(20), null); await more
  assert.deepEqual(page.logItems, updated)
})
