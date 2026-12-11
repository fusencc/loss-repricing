import { repeatedStatus, filterRecordItems, type BusinessDateRange, type RecordData, type RecordItem, type RecordStatusFilter } from './records-model.ts'

const pageSize = 10
const all = '全部'
const filterKey = (status: RecordStatusFilter, keyword: string) => JSON.stringify([status, keyword.trim().toLowerCase()])
const base = filterKey(all, '')
type Page = { items: RecordItem[]; total: number; counts: RecordData['counts']; matched: number; next: number | null; revision: number; at: number }

// 一个实例只属于一个部门、销售员和日期范围。未筛选末页到齐后，它就是筛选和导出的共同数据源。
export class SellerPages {
  readonly query: URLSearchParams
  revision = 0
  private pages = new Map<string, Page>()
  private shown = new Map<string, number>()
  private pending = new Map<string, Promise<Page>>()

  constructor(department: string, seller: string, range: BusinessDateRange) {
    this.query = new URLSearchParams({ view: 'seller', department, seller, start: range.start, end: range.end })
  }
  invalidate() { this.revision++ }
  private rememberShown(key: string, count: number) {
    this.shown.delete(key)
    this.shown.set(key, count)
    // 保留未筛选前缀；输入过的关键词不随会话无限累积。
    if (this.shown.size > 12) {
      const oldest = [...this.shown.keys()].find(k => k !== base)!
      this.shown.delete(oldest)
      this.pages.delete(oldest)
    }
  }
  onOpen() {
    const page = this.pages.get(base)
    if (page?.revision === this.revision && Date.now() - page.at >= 5_000) this.invalidate()
  }
  peek(status: RecordStatusFilter, keyword: string): Page | undefined {
    const key = filterKey(status, keyword)
    const full = this.pages.get(base)
    const exact = this.pages.get(key)
    if (!full || (full.revision !== this.revision && exact?.revision === this.revision)) return exact
    let source = full
    if (full.next !== null) {
      if (status === all || status === repeatedStatus) return exact
      const group = this.pages.get(filterKey(status, ''))
      if (group?.revision === this.revision && group.next === null) source = group
      else {
        // 即使“全部”尚未到齐，已加载的该状态行数等于服务端总数时，这个状态也已完整。
        const known = filterRecordItems(full.items, status, '')
        if (known.length !== full.counts[status]) return exact
        source = { ...full, items: known }
      }
    }
    const matches = key === base ? source.items : filterRecordItems(source.items, status, keyword)
    const take = this.shown.get(key) ?? pageSize
    return { ...source, items: matches.length > take ? matches.slice(0, take) : matches,
      matched: matches.length, next: take < matches.length ? take : null }
  }
  async load(status: RecordStatusFilter, keyword: string, append = false) {
    const key = filterKey(status, keyword)
    if (status === repeatedStatus) {
      const full = this.pages.get(base)
      if (!full || full.revision !== this.revision || full.next !== null) await this.exportItems()
      const page = this.peek(status, keyword)
      if (append && page?.next != null) this.rememberShown(key, page.next + pageSize)
      return this.peek(status, keyword)
    }
    const page = this.peek(status, keyword)
    if (page?.revision === this.revision) {
      if (!append || page.next === null) return page
      this.rememberShown(key, page.next + pageSize)
      const expanded = this.peek(status, keyword)
      if (expanded && expanded.items.length > page.items.length) return expanded
      await this.read(status, keyword, page.next, pageSize, page)
    } else {
      // 重新读取已展开的前缀，而不是让实时更新用十条覆盖用户刚追加的页。
      const limit = Math.max(pageSize, page?.items.length ?? 0, this.shown.get(key) ?? 0)
      const full = this.pages.get(base)
      if (key !== base && full?.next === null && full.items.length <= (this.shown.get(base) ?? pageSize)) {
        await this.read(all, '', 0, Math.max(pageSize, full.items.length))
        // 最新数据可能已超出曾经完整的前缀，此时仍需在服务端筛选。
        if (this.peek(status, keyword)?.revision !== this.revision && this.pages.get(base)?.revision === this.revision) {
          await this.read(status, keyword, 0, limit)
        }
      } else await this.read(status, keyword, 0, limit)
    }
    return this.peek(status, keyword)
  }
  async exportItems(): Promise<RecordItem[]> {
    const full = this.pages.get(base)
    if (full?.revision === this.revision && full.next === null && Date.now() - full.at < 5_000) return full.items
    return (await this.read(all, '', 0, null)).items
  }
  private read(status: RecordStatusFilter, keyword: string, offset: number, limit: number | null, prefix?: Page) {
    const key = filterKey(status, keyword)
    const revision = this.revision
    const jobKey = JSON.stringify([revision, key, offset, limit])
    const pending = this.pending.get(jobKey)
    if (pending) return pending
    const query = new URLSearchParams(this.query)
    if (limit !== null) for (const [k, v] of Object.entries({ limit, offset, status, keyword: keyword.trim() })) query.set(k, String(v))
    const job = (async () => {
      const response = await fetch(`/api/records?${query}`, { credentials: 'same-origin' })
      if (!response.ok) throw new Error('日志读取失败')
      const data: RecordData = await response.json()
      const page: Page = { items: prefix ? [...prefix.items, ...data.items] : data.items,
        total: data.total, counts: data.display_counts ?? data.counts, matched: data.matched_total ?? data.total,
        next: data.next_offset ?? null, at: Date.now(), revision }
      if (revision === this.revision) {
        // 同时导出返回的全集优先于在途的旧分页。
        const alreadyFull = this.pages.get(base)
        if (limit === null || !(alreadyFull?.revision === revision && alreadyFull.next === null)) {
          if (key === base && page.next === null) this.pages.clear()
          this.pages.set(key, page)
          if (limit !== null) this.rememberShown(key, Math.max(pageSize, page.items.length))
        }
      }
      return page
    })().finally(() => this.pending.delete(jobKey))
    this.pending.set(jobKey, job)
    return job
  }
}
