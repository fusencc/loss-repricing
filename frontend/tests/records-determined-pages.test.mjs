import assert from 'node:assert/strict'
import test from 'node:test'
import { SellerPages } from '../src/records-pages.ts'

test('a partial prefix that contains every row of a status can answer that status and its search locally', async t => {
  const pages = new SellerPages('department:sample', 'seller:sample', { start: '2026-12-01', end: '2026-12-01' })
  const rows = Array.from({ length: 18 }, (_, i) => ({ id: `id${i}`, key: { sku: `SKU-${i}` }, status: i === 1 ? '不调价' : '待处理' }))
  const requests = []
  t.mock.method(globalThis, 'fetch', async input => {
    const query = new URL(input, 'http://localhost').searchParams
    requests.push(Object.fromEntries(query))
    const filtered = rows.filter(row => (query.get('status') === '全部' || query.get('status') === row.status) && row.key.sku.toLowerCase().includes(query.get('keyword').toLowerCase()))
    const start = Number(query.get('offset')), end = start + Number(query.get('limit'))
    return { ok: true, json: async () => ({ items: filtered.slice(start, end), total: rows.length, matched_total: filtered.length,
      display_counts: { 已提价: 0, 待处理: 17, 不调价: 1 }, next_offset: end < filtered.length ? end : null }) }
  })
  assert.equal((await pages.load('全部', '')).next, 10)
  assert.deepEqual((await pages.load('不调价', 'sku-1')).items, [rows[1]])
  assert.deepEqual((await pages.load('已提价', '')).items, [])
  assert.equal(requests.length, 1)
  assert.deepEqual((await pages.load('待处理', 'sku-17')).items, [rows[17]])
  assert.equal(requests.length, 2, 'an unseen matching SKU still requires a range-wide server search')
})
