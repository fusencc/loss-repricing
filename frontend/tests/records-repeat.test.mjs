import test from 'node:test'
import assert from 'node:assert/strict'
import { filterRecordItems, repeatedStatus } from '../src/records-model.ts'

test('group all successful rows by shop and item before applying keyword', () => {
  const make = (id, shop, item, status, sku) => ({ id, status, key: { shop_id: shop, item_id: item, sku, product_id: 'parent' } })
  const a = make('1', 's', 'i', '已提价', 'before')
  const b = { ...make('2', 's', 'i', '已核验', 'after'), execution: { state: 'verified' } }
  const records = [a, a, b, make('3', 's', 'i', '不调价', ''), make('4', 's', 'j', '已提价', ''), make('5','t','i','已提价','')]
  assert.deepEqual(filterRecordItems(records, repeatedStatus, '').map(i => [i.id,i.repeatCount]), [['1',2],['2',2]])
  assert.deepEqual(filterRecordItems(records, repeatedStatus, 'after').map(i => i.id), ['2'])
})
