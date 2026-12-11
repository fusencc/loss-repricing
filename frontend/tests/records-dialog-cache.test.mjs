import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { createServer } from 'vite'
import { createRenderer, nextTick, ssrContextKey } from 'vue'

const deferred = () => {
  let resolve
  const promise = new Promise(yes => { resolve = yes })
  return { promise, resolve }
}

test('closing beyond five seconds preserves visible details while refreshing, with seller/date isolation', async t => {
  const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false }, appType: 'custom' })
  t.after(() => server.close())
  const { default: component } = await server.ssrLoadModule('/src/RecordsPage.vue')
  const names = ['document', 'window', 'localStorage', 'fetch', 'EventSource', 'HTMLButtonElement', 'Date']
  const originals = names.map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  const RealDate = Date
  let clock = RealDate.now(), app
  globalThis.Date = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : [clock])) }
    static now() { return clock }
  }
  t.after(() => {
    app?.unmount()
    for (const [name, descriptor] of originals) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    }
  })
  const reads = []
  const storage = { getItem: () => null, setItem() {} }
  class Button { focus() {} }
  Object.assign(globalThis, {
    document: Object.assign(new EventTarget(), { visibilityState: 'visible' }),
    window: { location: { search: '' }, localStorage: storage }, localStorage: storage,
    HTMLButtonElement: Button, EventSource: class { close() {} },
    fetch: url => {
      if (url.startsWith('/api/records/summary')) return Promise.resolve({ ok: false })
      const job = deferred()
      reads.push({ url: new URL(url, 'http://localhost'), ...job })
      return job.promise
    },
  })
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  app = renderer.createApp({ ...component, render: () => null }, { mode: 'demo' }).provide(ssrContextKey, {})
  const page = app.mount({}).$.setupState
  const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); await nextTick() }
  const event = { currentTarget: new Button() }
  const a = { id: 'seller:a', name: '甲' }, b = { id: 'seller:b', name: '乙' }
  const resolve = (index, items) => reads[index].resolve({ ok: true, json: async () => ({ items, total: items.length, counts: {}, next_offset: null }) })
  page.openSeller(a, event)
  await flush()
  assert.equal(page.detailLoading, true, 'first read still shows loading')
  resolve(0, [{ id: 'a-old' }])
  await flush()
  page.dialogOpen = false
  await flush()
  clock += 6_000
  page.openSeller(a, event)
  await flush()
  assert.equal(page.logItems[0].id, 'a-old', 'cached rows are visible before refresh completes')
  assert.equal(page.detailLoading, true, 'old rows have a lightweight updating indicator')
  assert.equal(reads.length, 2, 'expired details refresh in the background')
  resolve(1, [{ id: 'a-new' }])
  await flush()
  assert.equal(page.logItems[0].id, 'a-new')
  page.changeLogDate('start', '2026-01-01')
  await flush()
  assert.deepEqual(page.logItems, [], 'different dates do not display previous rows')
  resolve(2, [{ id: 'history' }])
  await flush()
  page.dialogOpen = false
  await flush()
  page.openSeller(a, event)
  await flush()
  assert.equal(page.logRange.start, '2026-01-01', 'same seller reopens the selected date range')
  assert.equal(page.logItems[0].id, 'history')
  assert.equal(reads.length, 3, 'fresh history reopens immediately without another read')
  page.dialogOpen = false
  await flush()
  page.openSeller(b, event)
  await flush()
  assert.deepEqual(page.logItems, [], 'another seller cannot see the last seller rows')
  assert.equal(reads[3].url.searchParams.get('seller'), b.id)
  assert.notEqual(page.logRange.start, '2026-01-01', 'another seller defaults to today')
  resolve(3, [{ id: 'b' }])
  await flush()
  page.dialogOpen = false
  await flush()
  page.changeLogDate('start', '2026-01-01')
  page.dialogOpen = true
  await flush()
  resolve(4, [{ id: 'b-history' }])
  await flush()
  page.dialogOpen = false
  await flush()
  const previousDay = page.logRange.end
  clock += 86_400_000
  page.openSeller(b, event)
  await flush()
  assert.notEqual(page.logRange.end, previousDay, 'reopening after Beijing midnight defaults to the new day')
  assert.equal(page.logRange.start, page.logRange.end)
  assert.deepEqual(page.logItems, [])
  resolve(5, [])
  await flush()

  page.filterDetails('待处理', 'DEMO')
  await flush()
  // The already loaded, empty day can satisfy the filter without a network request.
  assert.equal(reads.length, 6)
  page.changeLogDate('start', '2026-01-01')
  await flush()
  assert.equal(page.detailStatus, '待处理')
  assert.equal(page.detailKeyword, 'DEMO')
  assert.equal(reads[6].url.searchParams.get('start'), '2026-01-01')
  assert.equal(reads[6].url.searchParams.get('status'), '待处理')
  assert.equal(reads[6].url.searchParams.get('keyword'), 'DEMO')
  resolve(6, [{ id: 'filtered-history' }])
  await flush()
  assert.equal(page.logItems[0].id, 'filtered-history')

  page.changeLogDate('end', '2099-01-01')
  await flush()
  assert.equal(page.detailStatus, '待处理')
  assert.equal(reads[7].url.searchParams.get('end'), '2099-01-01')
  assert.equal(reads[7].url.searchParams.get('status'), '待处理')
  assert.equal(reads[7].url.searchParams.get('keyword'), 'DEMO')
  resolve(7, [])
  await flush()
  assert.equal(page.detailStatus, '待处理', 'an empty result does not reset the active status')
  assert.deepEqual(page.logItems, [])

  const source = await readFile(new URL('../src/RecordsPage.vue', import.meta.url), 'utf8')
  assert.match(source, /openedBusinessDate !== today\.start/)
  assert.doesNotMatch(source, /destroy-on-close/)
  assert.doesNotMatch(source, /details\.clear\(\)/)
})
