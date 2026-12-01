import test from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'vite'
import { createRenderer, nextTick, ssrContextKey } from 'vue'

test('seller dialog requests ten rows, appends only on demand, searches server range and exports unpaged', async t => {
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
  Object.assign(globalThis, {
    document: Object.assign(new EventTarget(), { visibilityState: 'visible' }),
    window: { location: { search: '' }, localStorage: storage }, localStorage: storage,
    HTMLButtonElement: Button, EventSource: class { close() {} },
    fetch: url => {
      if (url.startsWith('/api/records/summary')) return Promise.resolve({ ok: false })
      return new Promise(resolve => reads.push({ url: new URL(url, 'http://localhost'), resolve }))
    },
  })
  app = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
    .createApp({ ...component, render: () => null }, { mode: 'demo' }).provide(ssrContextKey, {})
  const page = app.mount({}).$.setupState
  const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); await nextTick() }
  const rows = Array.from({ length: 26 }, (_, i) => ({ id: `row-${i}` }))
  const respond = (index, items, next, matched = 26) => reads[index].resolve({ ok: true,
    json: async () => ({ items, total: 26, counts: {}, display_counts: { 已提价: 3, 待处理: 20, 不调价: 3 }, matched_total: matched, next_offset: next }) })
  page.openSeller({ id: 'seller:a', name: '甲' }, { currentTarget: new Button() })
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
