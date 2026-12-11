import test, { after, before } from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'vite'
import { createRenderer, createSSRApp, h, nextTick, ref, ssrContextKey } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { ID_INJECTION_KEY } from 'element-plus'
import { filterRecordBusinessDates } from '../src/records-model.ts'

let server, Component
before(async () => {
  server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false }, appType: 'custom' })
  Component = (await server.ssrLoadModule('/src/SellerRecordLogs.vue')).default
})
after(async () => { await server?.close() })

test('observe the actual list end only while that query has another page', async t => {
  const observations = []
  const globals = ['IntersectionObserver', 'document'].map(k => [k, Object.getOwnPropertyDescriptor(globalThis, k)])
  t.after(() => { for (const [k, descriptor] of globals) {
    if (descriptor) Object.defineProperty(globalThis, k, descriptor); else delete globalThis[k]
  } })
  globalThis.document = { visibilityState: 'visible' }
  globalThis.IntersectionObserver = class {
    constructor(callback, options) { this.callback = callback; this.options = options; observations.push(this) }
    observe(el) { this.observed = el }
    disconnect() { this.closed = true }
  }
  const status = ref('全部'), hasMore = ref(false), busy = ref(false)
  let requests = 0, resets = 0
  const child = { ...Component, render: () => null }
  const app = createRenderer({ createComment: () => ({}), insert() {}, remove() {}, parentNode: () => ({}), nextSibling: () => null }).createApp({
    render: () => h(child, { items: [], emptyMessage: '', status: status.value, hasMore: hasMore.value,
      loadingMore: busy.value, onMore() { requests++; busy.value = true } }) }).provide(ssrContextKey, {})
  const state = app.mount({}).$.subTree.component.setupState
  t.after(() => app.unmount())
  state.list = { clientHeight: 400, scrollTo() { resets++ } }; state.listEnd = { label: 'end' }
  await nextTick(); assert.equal(observations.length, 0, '8/8 needs no observer')
  hasMore.value = true; await nextTick()
  const first = observations[0]
  assert.equal(first.options.root, state.list); assert.equal(first.observed, state.listEnd)
  first.callback([{ isIntersecting: false }]); assert.equal(requests, 0)
  status.value = '待处理'; await nextTick(); assert.equal(first.closed, true); assert.equal(resets, 1)
  first.callback([{ isIntersecting: true }]); assert.equal(requests, 0, 'ignore queued callback from previous query')
  const second = observations[1]; second.callback([{ isIntersecting: true }]); await nextTick()
  second.callback([{ isIntersecting: true }]); assert.equal(requests, 1)
  hasMore.value = false; busy.value = false; await nextTick()
  second.callback([{ isIntersecting: true }]); assert.equal(requests, 1)
})

const item = () => ({
  id: 'compact-log', seller: { id: 'synthetic-seller', name: '测试销售员' }, status: '待核验',
  key: { sku: 'SYNTHETIC-001', item_id: '000123', product_id: 'PARENT-999', shop_id: 'SHOP-001', site: 'PH', platform: 'Tiktok' },
  shop_name: '合成测试店铺', first_margin: { amount: '-2.346', currency: 'CNY' },
  decision: { current_actual: '10', target_actual: '14.567', upload_price: '18.234',
    price_change: '4.567', trace: { station_currency: 'PHP' },
    stages: { currency: 'PHP', rows: [
      { key: 'original', label: '① 原实际营销价', price: '10', cny: '1.2', change_cny: null, change_percent: null },
      { key: 'loss', label: '② 补亏损', price: '12.345', cny: '1.4814', change_cny: '0.2814', change_percent: '23.45' },
      { key: 'break_even', label: '③ 利润校验', price: '14.567', cny: '1.74804', change_cny: '0.26664', change_percent: '18', profit_change_cny: '999.99' },
    ] } },
  execution: { uploaded_price: '18.236' },
})
const renderItems = (items, emptyMessage = '当天无记录。') => renderToString(createSSRApp(Component, { items, emptyMessage })
  .provide(ID_INJECTION_KEY, { prefix: 0, current: 0 }))
const render = row => renderItems([row])

test('historical counts sit next to a non-interactive state and do not replace the selected-date count', async () => {
  const row = { ...item(), status: '不调价', reason: '近期已有调价', historical_success_count: 4, repeatCount: 2 }
  const html = await render(row)
  assert.match(html, /<div class="records-log-state-heading"><span class="neutral records-status"><i><\/i>不调价<\/span><span class="records-log-history-count">历史提价 4 次<\/span><\/div><p class="records-log-reason">近期已有调价/)
  assert.match(html, /所选日期内成功提价 2 次/)
  assert.doesNotMatch(await render({ ...row, repeatCount: 4 }), /所选日期内成功提价/)
  assert.match(await render({ ...row, historical_success_count: 0, repeatCount: undefined }), /历史提价 0 次/)
  assert.doesNotMatch(await render({ ...row, historical_success_count: null }), /records-log-history-count/)
})

test('upload price label follows the saved upload column and falls back for old records', async () => {
  for (const [column, label] of [
    ['税前价格', '上传税前价'],
    ['税后价格', '上传税后价'],
    [undefined, '系统上传价'],
  ]) {
    const row = item()
    if (column !== undefined) row.execution.upload_column = column
    const html = await render(row)
    assert.ok(html.includes(`data-field="uploaded-price"><dt>${label}</dt><dd><strong>18.24 PHP</strong>`))
  }
})

test('the loss price omits trial profit hints including zero', async () => {
  const row = item()
  const loss = row.decision.stages.rows.find(stage => stage.key === 'loss')
  assert.doesNotMatch(await render(row), /按初步补亏后的营销价试算/)
  loss.trial_profit = '-1.0400'
  loss.trial_margin_percent = '-9.29'
  assert.doesNotMatch(await render(row), /按初步补亏后的营销价试算|每件利润|利润率/)
  loss.trial_profit = '0.0000'
  loss.trial_margin_percent = '0.00'
  assert.doesNotMatch(await render(row), /按初步补亏后的营销价试算|每件利润|利润率/)
})

test('status counts and rows reflect the selected dates, including zero counts', async () => {
  const rows = [{ ...item(), business_date: '2026-11-25' },
    { ...item(), id: 'second', status: '待处理', business_date: '2026-11-24' },
    { ...item(), id: 'third', status: '已核验', execution: { state: 'verified' }, business_date: '2026-11-26' }]
  const saved = structuredClone(rows)
  const html = await renderItems(filterRecordBusinessDates(rows, { start: '2026-11-24', end: '2026-11-25' }))
  for (const [name, count] of [['全部', 2], ['已提价', 0], ['待处理', 2], ['不调价', 0]]) {
    assert.ok(html.includes(`${name} <span class="records-log-filter-count">${count}</span>`))
  }
  assert.match(html, /data-record-id="compact-log"/)
  assert.match(html, /data-record-id="second"/)
  assert.doesNotMatch(html, /data-record-id="third"/)
  assert.deepEqual(rows, saved)
})

test('an empty date selection explains that there are no records for the date', async () => {
  const html = await renderItems([])
  assert.match(html, /当天无记录。/)
  assert.doesNotMatch(html, /可换状态或清空关键词|data-record-id=/)
})

test('compact log retains identity, status, three horizontal stage fields and upload evidence without formula text', async () => {
  const row = item()
  const original = structuredClone(row)
  const html = await render(row)
  assert.match(html, /SYNTHETIC-001/)
  assert.match(html, /<p>(?:(?!<\/p>).)*aria-label="复制店铺：合成测试店铺"(?:(?!<\/p>).)*<\/button>(?:(?!<\/p>).)*<span> \/ PH<\/span><\/p>/s)
  assert.doesNotMatch(html, /PH \/ Tiktok/)
  assert.equal(row.key.platform, 'Tiktok')
  assert.match(html, /class="attention records-status"><i><\/i>待处理/)
  assert.equal((html.match(/data-stage=/g) ?? []).length, 3)
  assert.equal((html.match(/class="records-stage-field"/g) ?? []).length, 6)
  assert.doesNotMatch(html, /<table|<thead|<tbody|<tr|scope="col"/)
  assert.match(html, /<dt>原营销价<\/dt><dd><strong class="records-value-red">10 PHP<\/strong>/)
  assert.match(html, /<dt>需补亏损<\/dt><dd><strong class="">12\.35 PHP<\/strong>/)
  assert.match(html, /<dt>利润校验变动<\/dt><dd><strong class="">14\.57 PHP<\/strong>/)
  assert.match(html, /<header class="records-log-heading">.*商品ID：000123.*<\/header>/s)
  assert.doesNotMatch(html, /<header class="records-log-heading">(?:(?!<\/header>).)*修正一次毛利/s)
  assert.match(html, /data-field="first-margin"><dt>修正一次毛利<\/dt><dd><strong class="records-value-red">-2\.35 CNY<\/strong>/)
  assert.equal((html.match(/<dt>修正一次毛利<\/dt>/g) ?? []).length, 1)
  assert.equal((html.match(/系统上传价/g) ?? []).length, 1)
  assert.match(html, /class="records-stage-field" data-field="uploaded-price"><dt>系统上传价<\/dt><dd><strong>18\.24 PHP<\/strong><\/dd><\/div><div class="records-stage-field" data-field="updated-time">.*?<\/div><\/dl>/)
  assert.doesNotMatch(html, /折合人民币|1\.75 元|建议上传价|18\.23 PHP/)
  for (const text of ['10 PHP', '12.35 PHP', '14.57 PHP']) {
    assert.ok(html.includes(text), `missing saved display: ${text}`)
  }
  assert.match(html, /<dl class="records-log-stages" aria-label="毛利与价格明细">/)
  assert.doesNotMatch(html, /records-stage-change|比上一环节增加|涨幅|\+0\.27 元|\+18%/)
  const { readFile } = await import('node:fs/promises')
  const source = await readFile(new URL('../src/SellerRecordLogs.vue', import.meta.url), 'utf8')
  const css = await readFile(new URL('../src/records.css', import.meta.url), 'utf8')
  assert.doesNotMatch(source, /stageChangeLabel|stagePercentLabel|isIncrease|records-stage-change/)
  assert.doesNotMatch(css, /records-stage-change/)
  assert.doesNotMatch(html, /records-stage-table|可横向滚动/)
  assert.doesNotMatch(html, /records-stage-formula|公式：|P＋Δ|在线利润率导致的变动|999\.99/)
  assert.deepEqual(row, original)
})

test('upload is a peer price field and all execution statuses occupy a separate rightmost top-aligned column', async () => {
  for (const [status, tone, label] of [
    ['已核验', 'verified', '已提价'], ['待核验', 'attention', '待处理'],
    ['待处理', 'attention', '待处理'], ['不调价', 'neutral', '不调价'],
  ]) {
    const row = item()
    row.status = status
    if (status === '已核验') row.execution.state = 'verified'
    const original = structuredClone(row)
    const html = await render(row)
    assert.match(html, new RegExp(`<div class="records-stage-field" data-field="uploaded-price"><dt>系统上传价</dt><dd><strong>18\\.24 PHP</strong></dd></div><div class="records-stage-field" data-field="updated-time"><dt>最近更新</dt><dd class="records-log-time"><span>—</span></dd></div></dl>(?:<!--.*?-->)*<div class="records-log-state" aria-label="执行状态"><div class="records-log-state-heading"><span class="${tone} records-status"><i></i>${label}</span>(?:<!--.*?-->)*</div><p class="records-log-reason">${status === '已核验' ? '提价上传完成' : status === '不调价' ? '原因未记录' : status === '待核验' ? '改价结果待确认，请到店铺后台查看，勿重复改价' : '暂未查明原因，请把商品 ID 发给技术'}</p></div>`))
    assert.equal((html.match(/class="records-log-state"/g) ?? []).length, 1)
    assert.doesNotMatch(html, /<dl[^>]*>(?:(?!<\/dl>).)*records-log-state/s)
    assert.doesNotMatch(html, /<header class="records-log-heading">(?:(?!<\/header>).)*records-log-state/s)
    assert.deepEqual(row, original)
  }
  const { readFile } = await import('node:fs/promises')
  const css = await readFile(new URL('../src/records.css', import.meta.url), 'utf8')
  assert.match(css, /\.records-log\{display:grid;grid-template-columns:minmax\(min-content,1\.2fr\) minmax\(0,4fr\) minmax\(120px,\.85fr\);align-items:start;/)
  assert.match(css, /\.records-log-state\{grid-column:3;grid-row:1;align-self:start;justify-self:stretch;display:flex;flex-direction:column;align-items:center;gap:7px;min-width:0\}/)
  assert.match(css, /\.records-log-stages\{display:grid;grid-template-columns:repeat\(6,minmax\(0,1fr\)\);align-items:start;/)
  assert.match(css, /@media\(max-width:900px\)\{[\s\S]*?\.records-log-state\{grid-column:2;grid-row:1\}[\s\S]*?\.records-log-stages\{grid-column:1\/-1;grid-row:2\}/)
  assert.match(css, /@media\(max-width:680px\)\{\s*\.records-log\{padding:12px 0;gap:10px\}\s*\.records-log-stages\{grid-template-columns:repeat\(2,minmax\(0,1fr\)\)\}/)
  assert.doesNotMatch(css, /records-log-uploads|records-log-prices/)
  assert.doesNotMatch(css, /\.records-log-state\{[^}]*(?:position:|transform:|margin:|top:)/)
})

test('long saved upload amounts remain a single peer field with a separate status', async () => {
  const row = item()
  row.execution.uploaded_price = '12345678901234567890.236'
  const original = structuredClone(row)
  const html = await render(row)
  assert.match(html, /data-field="uploaded-price"><dt>系统上传价<\/dt><dd><strong>12345678901234567890\.24 PHP<\/strong><\/dd><\/div><div class="records-stage-field" data-field="updated-time">.*?<\/div><\/dl>/)
  assert.match(html, /<div class="records-log-state" aria-label="执行状态">/)
  assert.deepEqual(row, original)
  const { readFile } = await import('node:fs/promises')
  const css = await readFile(new URL('../src/records.css', import.meta.url), 'utf8')
  assert.match(css, /\.records-stage-field\{min-width:0\}/)
  assert.match(css, /\.records-stage-field dd\{margin:0;overflow-wrap:anywhere\}/)
})

test('only negative recorded margin and recorded original stage price are red', async () => {
  for (const [amount, red] of [['-0.0001', true], ['-0.00', false], ['0', false], ['2.5', false]]) {
    const row = item()
    row.first_margin.amount = amount
    const html = await render(row)
    assert.match(html, new RegExp(`<dt>修正一次毛利</dt><dd><strong class="${red ? 'records-value-red' : ''}">`))
    assert.match(html, /<dt>原营销价<\/dt><dd><strong class="records-value-red">10 PHP/)
    assert.match(html, /<dt>需补亏损<\/dt><dd><strong class="">/)
  }
  const row = item()
  row.decision.stages.rows[0].price = null
  assert.match(await render(row), /<dt>原营销价<\/dt><dd><strong class="">未记录/)
})

test('不调价且没有阶段证据时显示统一标签但不虚构阶段金额', async () => {
  const row = item()
  row.status = '不调价'
  row.decision.stages = null
  const html = await render(row)
  for (const label of ['原营销价', '需补亏损', '利润校验变动', '系统上传价']) assert.ok(html.includes(label))
  assert.doesNotMatch(html, /调整前实际价|价格变动|目标实际价/)
  assert.match(html, /<dt>需补亏损<\/dt><dd><strong>未记录<\/strong>/)
  assert.match(html, /<dt>利润校验变动<\/dt><dd><strong>未记录<\/strong>/)
})

test('records without stage evidence keep their existing saved two-price display', async () => {
  const row = item()
  row.decision.stages = null
  const html = await render(row)
  for (const text of ['调整前实际价', '10 PHP', '价格变动', '+4.57 PHP', '目标实际价', '14.57 PHP', '系统上传价']) {
    assert.ok(html.includes(text), `missing historical display: ${text}`)
  }
  assert.doesNotMatch(html, /records-stage-table|data-stage=|公式：/)
})

test('missing upload and ERP margin evidence are not replaced by other saved values', async () => {
  const row = item()
  row.first_margin = null
  row.corrected_first_margin = { amount: '-999.11', currency: null }
  row.execution = { uploaded_price: null, actual_price: '987.65' }
  const html = await render(row)
  assert.match(html, /<dt>修正一次毛利<\/dt><dd><strong class="">未记录<\/strong>/)
  assert.match(html, /<dt>系统上传价<\/dt><dd><strong>未记录<\/strong><\/dd>/)
  assert.doesNotMatch(html, /18\.23 PHP|987\.65|999\.11/)
})

test('skipped records show a plain dash only for the missing ID and keep the other ID copyable', async () => {
  for (const missing of [undefined, null, '']) {
    for (const [field, label, keptLabel, keptId] of [
      ['item_id', '商品ID', '产品ID', 'PARENT-999'],
      ['product_id', '产品ID', '商品ID', '000123'],
    ]) {
      const row = item()
      row.status = '不调价'
      row.key[field] = missing
      const html = (await render(row)).replace(/<!--[\s\S]*?-->/g, '')
      assert.ok(html.includes(`<p>${label}：—</p>`))
      assert.ok(!html.includes(`复制${label}：`))
      assert.ok(html.includes(`aria-label="复制${keptLabel}：${keptId}"`))
      assert.match(html, /data-stage="original"/)
      assert.match(html, /<dt>系统上传价<\/dt><dd><strong>18\.24 PHP<\/strong><\/dd>/)
    }
  }
})

test('item ID stays a single text-only copy target while SKU keeps its icon and phone identity has its own row', async () => {
  const row = item()
  row.key.item_id = '1731919633741415702'
  const html = await render(row)
  const buttons = [...html.matchAll(/<button[^>]*class="records-id-copy-button\b[\s\S]*?<\/button>/g)].map(match => match[0])
  assert.equal(buttons.length, 4)
  assert.match(buttons[0], /复制SKU：SYNTHETIC-001[\s\S]*<svg/)
  assert.match(buttons[1], /复制店铺：合成测试店铺/)
  assert.doesNotMatch(buttons[1], /SHOP-001| \/ PH|<svg/)
  assert.match(buttons[2], /复制商品ID：1731919633741415702/)
  assert.match(buttons[2], /title="点击复制商品ID"/)
  assert.match(buttons[2], /<span[^>]*>商品ID：1731919633741415702<\/span>/)
  assert.doesNotMatch(buttons[2], /<svg|<br|复制<\/span>/)
  assert.match(buttons[3], /复制产品ID：PARENT-999/)
  assert.match(buttons[3], /<span[^>]*>产品ID：PARENT-999<\/span>/)
  assert.doesNotMatch(buttons[3], /<svg|<br/)
  assert.ok(html.indexOf('商品ID：1731919633741415702') < html.indexOf('产品ID：PARENT-999'))
  const { readFile } = await import('node:fs/promises')
  const css = await readFile(new URL('../src/records.css', import.meta.url), 'utf8')
  const source = await readFile(new URL('../src/RecordIdCopy.vue', import.meta.url), 'utf8')
  assert.match(source, /showIcon\?: boolean/)
  assert.match(source, /showIcon: true/)
  assert.match(source, /<CopyDocument v-if="showIcon"/)
  assert.match(css, /\.records-id-copy-text-only \.records-id-copy-button\{white-space:nowrap\}/)
  assert.match(css, /@media\(max-width:480px\)\{[\s\S]*?\.records-log-heading\{grid-column:1;grid-row:1\}[\s\S]*?\.records-log-state\{grid-column:1;grid-row:2;align-items:flex-start\}[\s\S]*?\.records-log-stages\{grid-column:1;grid-row:3\}/)
  assert.doesNotMatch(css, /text-overflow:ellipsis/)
})

test('the fallback shop ID alone is copyable, not the slash or the site', async () => {
  const row = item()
  row.shop_name = ''
  row.key.shop_id = '1912442718471573506'
  row.key.site = 'MY'
  const html = await render(row)
  assert.match(html, /aria-label="复制店铺：1912442718471573506"/)
  assert.match(html, /<span[^>]*>1912442718471573506<\/span>(?:<!--.*?-->)*<\/button>.*?<span> \/ MY<\/span>/s)
  assert.doesNotMatch(html, /aria-label="复制店铺：[^"]*MY/)
})

test('identity copy buttons expose names and empty local live regions; missing values remain plain text', async () => {
  const html = await render(item())
  assert.match(html, /<h3>.*<button type="button" class="records-id-copy-button\b[^"]*" aria-label="复制SKU：SYNTHETIC-001" title="点击复制SKU"/s)
  assert.match(html, /aria-label="复制商品ID：000123" title="点击复制商品ID"/)
  assert.match(html, /<span[^>]*>商品ID：000123<\/span>/)
  assert.equal((html.match(/<span class="records-sr" role="status"[^>]*><\/span>/g) ?? []).length, 4)
  assert.doesNotMatch(html, /records-id-copy-feedback|已复制。|复制失败/)
  const { readFile } = await import('node:fs/promises')
  const source = await readFile(new URL('../src/RecordIdCopy.vue', import.meta.url), 'utf8')
  assert.doesNotMatch(source, /ElMessage/)
  assert.match(source, /await copyRecordId\(props\.value, props\.label, document\)/)
  assert.match(source, /<ElTooltip v-if="feedback" visible virtual-triggering :virtual-ref="button"/)
  assert.match(source, /window\.setTimeout\(.*result\.duration\)/)
  const row = item()
  row.key.sku = ''
  row.key.item_id = ''
  row.key.product_id = ''
  row.shop_name = ''
  row.key.shop_id = ''
  const missing = (await render(row)).replace(/<!--[\s\S]*?-->/g, '')
  assert.match(missing, /SKU 未记录/)
  assert.match(missing, /<p>商品ID：—<\/p>/)
  assert.match(missing, /<p>产品ID：—<\/p>/)
  assert.doesNotMatch(missing, /records-id-copy-button/)
})

test('pending badges show the current cause and action while skipped records retain saved reasons', async () => {
  for (const status of ['待处理', '待核验', '不调价']) {
    const row = item()
    row.status = status
    row.reason = status === '不调价' ? '近72小时内有调价记录\n人工保护；来源待核实'
      : '候选明细未匹配到当前在线子 SKU'
    row.process = [{ reason: '旧尝试原因，不应替代当前原因' }]
    const original = structuredClone(row)
    const html = await render(row)
    if (status === '不调价') assert.match(html, /<p class="records-log-reason">近72小时内有调价记录\n人工保护；来源待核实<\/p>/)
    else {
      assert.match(html, status === '待核验' ? /<p class="records-log-reason">改价结果待确认，请到店铺后台查看，勿重复改价<\/p>/ : /<p class="records-log-reason">系统没找到对应的 SKU<\/p>/)
      assert.doesNotMatch(html, /近72小时内有调价记录|人工保护；来源待核实/)
    }
    assert.doesNotMatch(html, /旧尝试原因|实际有效价已回读核验成功/)
    assert.deepEqual(row, original)
  }
})

test('missing saved reasons are explicit and never inferred from other evidence', async () => {
  for (const status of ['待处理', '待核验', '不调价']) {
    for (const reason of [undefined, null, '', '   ']) {
      const row = item()
      Object.assign(row, { status, reason, seven_days_sales: 22 })
      const html = await render(row)
      if (status === '不调价') assert.match(html, /<p class="records-log-reason">原因未记录<\/p>/)
      else assert.match(html, status === '待核验' ? /<p class="records-log-reason">改价结果待确认，请到店铺后台查看，勿重复改价<\/p>/ : /<p class="records-log-reason">暂未查明原因，请把商品 ID 发给技术<\/p>/)
      assert.doesNotMatch(html, /三天调价保护|7天销量|实际有效价已回读核验成功/)
    }
  }
})

test('verified records use the requested fixed explanation and historical reasons stay unchanged', async () => {
  const row = item()
  row.status = '已核验'
  row.execution.state = 'verified'
  row.reason = '保存的旧执行文案'
  const html = await render(row)
  assert.match(html, /<p class="records-log-reason">提价上传完成<\/p>/)
  assert.doesNotMatch(html, /保存的旧执行文案/)
  assert.equal(row.reason, '保存的旧执行文案')
})

test('saved historical threshold reasons are displayed as text, escaped, and never re-evaluated', async () => {
  const row = item()
  row.status = '不调价'
  row.reason = '历史原因：7天销量>21；<script>不执行</script>'
  const html = await render(row)
  assert.match(html, /历史原因：7天销量&gt;21；&lt;script&gt;不执行&lt;\/script&gt;/)
  assert.doesNotMatch(html, /<script>/)
  const { readFile } = await import('node:fs/promises')
  const css = await readFile(new URL('../src/records.css', import.meta.url), 'utf8')
  assert.match(css, /\.records-log-state \.records-log-reason\{[^}]*white-space:pre-wrap;overflow-wrap:anywhere/)
  assert.match(css, /grid-template-columns:minmax\(min-content,1fr\) minmax\(0,\.8fr\)/)
})

test('skipped records without stages show required labels without inventing loss or profit from two prices', async () => {
  const row = item()
  row.status = '不调价'
  row.decision.stages = null
  row.decision.price_change = '99999'
  row.execution = null
  const saved = structuredClone(row)
  const html = await render(row)
  for (const label of ['原营销价', '需补亏损', '利润校验变动', '系统上传价']) assert.ok(html.includes(`<dt>${label}</dt>`))
  assert.match(html, /<dt>原营销价<\/dt><dd><strong[^>]*>10 PHP<\/strong>/)
  assert.match(html, /<dt>需补亏损<\/dt><dd><strong>未记录<\/strong>/)
  assert.match(html, /<dt>利润校验变动<\/dt><dd><strong>未记录<\/strong>/)
  assert.match(html, /<dt>系统上传价<\/dt><dd><strong>未记录<\/strong>/)
  assert.doesNotMatch(html, /调整前实际价|目标实际价|价格变动|99999|14\.57 PHP|18\.23 PHP/)
  assert.deepEqual(row, saved)
})

test('upload acceptance uses priced badge without rewriting original verification evidence', async () => {
  const row = item()
  row.execution = { state: 'accepted', uploaded_price: '18.236', actual_price: null }
  row.reason = '上传已受理，等待实际价格回读'
  const saved = structuredClone(row)
  const html = await render(row)
  assert.match(html, /class="verified records-status"><i><\/i>已提价/)
  assert.match(html, /<p class="records-log-reason">提价上传完成<\/p>/)
  assert.doesNotMatch(html, /实际有效价已回读核验成功/)
  assert.deepEqual(row, saved)
})

test('optional reference evidence and price-cap explanation remain accessible', async () => {
  const row = item()
  row.decision.sku_price_reference = { marketing_price: '14.567', currency: 'PHP', samples: [] }
  row.decision.price_limit = { applied: true, upper_actual: '14.567', reduction_amount: '0.2' }
  const html = await render(row)
  assert.match(html, /同 SKU Top3 营销参考价/)
  assert.match(html, /目标营销价上限/)
  assert.match(html, /参考价优先/)
  assert.doesNotMatch(html, /records-stage-formula|公式：/)
})
