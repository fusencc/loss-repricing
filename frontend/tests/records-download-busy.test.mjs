import test from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'vite'
import { createRenderer, nextTick, ssrContextKey } from 'vue'
import { todayBusinessDateRange } from '../src/records-model.ts'

const deferred = () => {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

test('actual page keeps each download busy through fetch and Excel, shares details, restores failures and isolates departments', async t => {
  const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false }, appType: 'custom',
    plugins: [{ name: 'deferred-excel-test', enforce: 'pre', transform(code, id) {
      if (id.endsWith('/src/records-download.ts')) return 'export const downloadSellerExcel = (...args) => globalThis.__recordsDownload(...args)'
    } }] })
  t.after(() => server.close())
  const { default: component } = await server.ssrLoadModule('/src/RecordsPage.vue')
  const originals = ['document', 'window', 'localStorage', 'fetch', 'EventSource', '__recordsDownload']
    .map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  let app
  t.after(() => {
    app?.unmount()
    for (const [name, descriptor] of originals) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    }
  })
  const reads = [], exports = []
  const storage = { getItem: () => null, setItem() {} }
  Object.assign(globalThis, {
    document: Object.assign(new EventTarget(), { visibilityState: 'visible' }),
    window: { location: { search: '' }, localStorage: storage }, localStorage: storage,
    EventSource: class { close() {} },
    fetch: url => {
      if (url.startsWith('/api/records/summary')) return Promise.resolve({ ok: false })
      const job = deferred()
      reads.push({ url: new URL(url, 'http://localhost'), ...job })
      return job.promise
    },
    __recordsDownload: (...args) => {
      const job = deferred()
      exports.push({ args, ...job })
      return job.promise
    },
  })
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  app = renderer.createApp({ ...component, render: () => null }, { mode: 'demo' }).provide(ssrContextKey, {})
  const page = app.mount({}).$.setupState
  const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); await nextTick() }
  const a = { id: 'seller:a', name: '甲' }, b = { id: 'seller:b', name: '乙' }
  const dept = page.department
  const range = todayBusinessDateRange()
  const first = page.downloadTodaySeller(a)
  assert.equal(page.downloadBusy(a.id), true, 'busy changes synchronously on click')
  assert.equal(page.downloadBusy(b.id), false)
  await page.downloadTodaySeller(a)
  assert.equal(reads.length, 1, 'duplicate clicks never start another read')
  assert.deepEqual(Object.fromEntries(reads[0].url.searchParams), { view: 'seller', department: dept, seller: a.id, ...range })
  const shared = page.sellerDetails(a.id, range)
  const dialog = page.downloadRange(a, range, 'dialog')
  assert.equal(reads.length, 1, 'dialog and download reuse the pending complete detail read')
  assert.equal(page.downloadBusy(a.id, 'dialog'), true)
  const items = Array.from({ length: 150 }, (_, i) => ({ id: `today-${i}`, business_date: range.start }))
  reads[0].resolve({ ok: true, json: async () => ({ items }) })
  await shared
  await flush()
  assert.equal(exports.length, 2)
  assert.equal(exports[0].args[0].items.length, 150, 'exports all daily rows, never the summary preview')
  assert.deepEqual(exports[0].args[2], range)
  assert.equal(page.downloadBusy(a.id), true, 'Excel generation remains busy after fetch resolves')
  exports[1].resolve()
  await dialog
  assert.equal(page.downloadBusy(a.id, 'dialog'), false)
  assert.equal(page.downloadBusy(a.id), true, 'dialog completion cannot reset row busy')
  const other = page.downloadTodaySeller(b)
  assert.equal(page.downloadBusy(b.id), true)
  reads[1].reject(new Error('read failed'))
  await other
  assert.equal(page.downloadBusy(b.id), false)
  assert.match(page.downloadError, /未成功/)
  page.changeDepartment('department:Tiktok五部')
  assert.equal(page.downloadBusy(a.id), false, 'same seller in another department is independent')
  const switched = page.downloadTodaySeller(a)
  assert.equal(reads[2].url.searchParams.get('department'), 'department:Tiktok五部')
  exports[0].reject(new Error('Excel failed'))
  await first
  assert.equal(page.downloadBusy(a.id), true, 'old department finally cannot reset new department busy')
  reads[2].resolve({ ok: true, json: async () => ({ items: [] }) })
  await flush()
  exports[2].reject(new Error('Excel failed'))
  await switched
  assert.equal(page.downloadBusy(a.id), false)
  assert.match(page.downloadError, /未成功/)
  const cached = page.downloadTodaySeller(a)
  await flush()
  assert.equal(reads.length, 3, 'fresh cache starts Excel without another fetch or intentional delay')
  assert.equal(exports.length, 4)
  exports[3].resolve()
  await cached
  assert.equal(page.downloadBusy(a.id), false)
  assert.equal(page.downloadError, '')
})
