<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, shallowRef, watch } from 'vue'
import { Download, Monitor, Moon, Search, Sunny } from '@element-plus/icons-vue'
import { ElDatePicker } from 'element-plus'
import { api, timeLabel, type Principal } from './api'
import { connectRecords } from './records-live'
import { SellerPages } from './records-pages'
import { repeatedStatus, filterRecordItems, recordTone, recordDisplayStates, recordDepartments, initialRecordDepartment, sortedSellerSummaries,
  todayBusinessDateRange, type RecordStatusFilter, type BusinessDateRange, type RecordData, type SellerGroup, type SellerSummary, type RecordSummary, type RecordItem } from './records-model'
import { formatDecimal } from './decimal-display'
import { downloadSellerExcel } from './records-download'
import SellerRecordLogs from './SellerRecordLogs.vue'
import RecordsDots from './RecordsDots.vue'
import repricingLogo from './assets/repricing-logo.png'
import './records.css'
import './records-ios.css'

const props = defineProps<{ mode: string; principal?: Principal | null; readOnly?: boolean }>()
const emit = defineEmits<{ logout: [] }>()
const roleLabel = computed(() => ({ admin: '管理员', manager: '主管', sales: '销售员' }[props.principal?.role || 'sales']))
const themeKey = 'loss-repricing:records-theme'
let savedTheme: string | null = null
try { savedTheme = window.localStorage.getItem(themeKey) } catch { /* 存储不可用时跟随系统。 */ }
const themePreference = ref<'system' | 'light' | 'dark'>(savedTheme === 'light' || savedTheme === 'dark' ? savedTheme : 'system')
const systemThemeQuery = window.matchMedia?.('(prefers-color-scheme: dark)')
const systemDark = ref(systemThemeQuery?.matches ?? true)
const theme = computed(() => themePreference.value === 'system' ? (systemDark.value ? 'dark' : 'light') : themePreference.value)
const themeClass = computed(() => `theme-${theme.value}`)
function updateSystemTheme(event: MediaQueryListEvent) {
  systemDark.value = event.matches
}
const themeLabels = { system: '跟随系统', light: '浅色', dark: '深色' } as const
const nextTheme = computed(() => ({ system: 'light', light: 'dark', dark: 'system' } as const)[themePreference.value])
const themeButtonLabel = computed(() => `外观：${themeLabels[themePreference.value]}，点击切换到${themeLabels[nextTheme.value]}`)
function toggleTheme() {
  const preference = nextTheme.value
  themePreference.value = preference
  try { window.localStorage.setItem(themeKey, preference) } catch { /* 存储不可用时仍可切换。 */ }
}
const departmentPreferenceKey = 'loss-repricing:records-department'
const requestedDepartment = new URLSearchParams(window.location.search).get('department')
let savedDepartment: string | null = null
try {
  savedDepartment = window.localStorage.getItem(departmentPreferenceKey)
} catch { /* 浏览器禁用本地存储时仍可正常查看。 */ }
const department = ref(initialRecordDepartment(requestedDepartment, savedDepartment))
const departments = recordDepartments
const snapshots = new Map<string, RecordSummary>()
const liveFrames = new Map<string, string>()
const visibleDepartment = ref('')
const directories = new Map<string, SellerSummary[]>()
const directoryRevision = ref(0)
const data = shallowRef<RecordSummary | null>(null)
const error = ref('')
const loading = computed(() => !data.value && !groups.value.length && !error.value)
const refreshing = ref(false)
const downloadError = ref('')
const downloads = ref(new Set<string>())
function downloadKey(seller: string, scope = 'today', dept = department.value) {
  return JSON.stringify([dept, seller, scope])
}
function downloadBusy(seller: string, scope = 'today') {
  return downloads.value.has(downloadKey(seller, scope))
}
const dialogOpen = ref(false)
const logTitle = computed(() => `${activeSeller.value?.name ?? '销售员'}的提价日志`)
const selectedSeller = ref<string | null>(null)
const sellerQuery = ref('')
const searchInput = ref<HTMLInputElement | null>(null)
const todayRange = ref(todayBusinessDateRange())
const groups = computed(() => {
  void directoryRevision.value
  return sortedSellerSummaries(data.value?.sellers ?? directories.get(department.value) ?? [])
})
const counts = computed(() => data.value?.counts ?? { 已提价: 0, 待处理: 0, 不调价: 0 })
// 仅筛选当前部门已读取的姓名；保留完整人员记录，不改变部门汇总或下载内容。
const visibleGroups = computed(() => {
  const query = sellerQuery.value.trim().toLocaleLowerCase()
  return query ? groups.value.filter(group => group.name.toLocaleLowerCase().includes(query)) : groups.value
})
const activeSeller = computed(() => groups.value.find(group => group.id === selectedSeller.value))
const logRange = ref(todayBusinessDateRange())
const logItems = shallowRef<RecordItem[]>([])
const detailLoading = ref(false)
const detailHasLoaded = ref(false)
const detailError = ref('')
const retryAppend = ref(false)
const detailTotal = ref(0)
const detailCounts = ref<RecordData['counts']>({})
const detailMatchedTotal = ref(0)
const detailNextOffset = ref<number | null>(null)
const detailMoreLoading = ref(false)
const detailStatus = ref<RecordStatusFilter>('全部')
const detailKeyword = ref('')
const details = new Map<string, SellerPages>()
function sellerPages(id: string, range: BusinessDateRange, dept = department.value) {
  const key = JSON.stringify([dept, id, range.start, range.end])
  const pages = details.get(key) ?? new SellerPages(dept, id, range)
  details.delete(key)
  details.set(key, pages)
  if (details.size > 16) details.delete(details.keys().next().value!)
  return pages
}
const departmentName = computed(() => departments.find(entry => entry.id === department.value)?.name ?? '部门提价记录')
const sellerCount = computed(() => data.value?.today_sellers ?? 0)
const states = recordDisplayStates
let dayTimer: ReturnType<typeof setInterval> | undefined
let disconnect: (() => void) | undefined

function updateToday() {
  const range = todayBusinessDateRange()
  if (range.start !== todayRange.value.start) todayRange.value = range
}
let request = 0
let opener: HTMLElement | null = null

function stopLive() {
  ++request
  visibleDepartment.value = ''
  disconnect?.()
  disconnect = undefined
  refreshing.value = false
}

function startLive() {
  updateToday()
  stopLive()
  if (document.visibilityState !== 'visible') return
  const current = request
  const id = department.value
  error.value = ''
  refreshing.value = true
  disconnect = connectRecords<RecordSummary>(id, (response, frame) => {
    if (current !== request || response.department !== id) return
    // 首帧建立基线；重连重播相同摘要时恢复连接状态，不重读销售员。
    const previous = liveFrames.get(id)
    const changed = previous !== undefined && previous !== frame
    visibleDepartment.value = id
    refreshing.value = false
    error.value = ''
    if (previous === frame) return
    liveFrames.set(id, frame)
    if (changed) for (const pages of details.values()) {
      if (pages.query.get('department') === id) pages.invalidate()
    }
    saveDirectory(response)
    snapshots.set(id, response)
    data.value = response
    if (changed && dialogOpen.value && activeSeller.value) void loadDetails()
    if (dialogOpen.value && !activeSeller.value) dialogOpen.value = false
  }, () => {
    if (current !== request) return
    refreshing.value = false
    error.value = '实时连接中断，正在重新连接；当前记录可能不是最新状态'
    // EventSource 不提供断开原因，由统一的 401 处理清除已失效的登录态。
    if (props.principal) void api.get('/auth/me').catch(() => undefined)
  })
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible') startLive()
  else stopLive()
}

function changeDepartment(id: string) {
  if (department.value === id) return
  department.value = id
  try {
    window.localStorage.setItem(departmentPreferenceKey, id)
  } catch { /* 本地存储不可用不影响切换。 */ }
  dialogOpen.value = false
  selectedSeller.value = null
  sellerQuery.value = ''
  data.value = snapshots.get(id) ?? null
  error.value = ''
  opener = null
  startLive()
}

let openedBusinessDate = ''
function openSeller(group: SellerGroup, event: MouseEvent) {
  const target = event.currentTarget as HTMLElement
  opener = target instanceof HTMLButtonElement ? target : target.querySelector<HTMLButtonElement>('.records-person-button')
  opener?.focus()
  const today = todayBusinessDateRange()
  if (selectedSeller.value !== group.id || openedBusinessDate !== today.start) logRange.value = today
  openedBusinessDate = today.start
  selectedSeller.value = group.id
  downloadError.value = ''
  dialogOpen.value = true
}

function changeLogDate(boundary: keyof BusinessDateRange, value: string) {
  const { start, end } = logRange.value
  logRange.value = boundary === 'start'
    ? { start: value, end: value > end ? value : end }
    : { start: value < start ? value : start, end: value }
  downloadError.value = ''
}

function saveDirectory(response: RecordSummary) {
  directories.set(response.department, response.sellers.map(group => ({ ...group, items: [], latestPriced: null })))
  directoryRevision.value++
}
function sellerDetails(id: string, range: BusinessDateRange, dept = department.value) {
  return sellerPages(id, range, dept).exportItems()
}
const focusReads = ref(0)
async function prefetchSeller(group: SellerGroup) {
  const today = todayBusinessDateRange()
  const pages = sellerPages(group.id, selectedSeller.value === group.id && openedBusinessDate === today.start ? logRange.value : today)
  pages.onOpen()
  focusReads.value++
  try { await pages.load('全部', '') } catch { /* 打开时可重试。 */ }
  finally { focusReads.value-- }
}

// 当前摘要已呈现、销售员读取已结束后，每个空闲回调只发一个其他部门摘要。
watch(() => focusReads.value || downloads.value.size || (dialogOpen.value && (detailLoading.value || detailMoreLoading.value))
  ? '' : visibleDepartment.value, (current, _, onCleanup) => {
  if (!current) return
  const remaining = departments.filter(entry => entry.id !== current && !snapshots.has(entry.id))
  const controller = new AbortController()
  const { signal } = controller
  let cancelIdle: (() => void) | undefined
  onCleanup(() => { cancelIdle?.(); controller.abort() })
  function scheduleNext() {
    const entry = remaining.shift()
    if (!entry || signal.aborted) return
    const read = async () => {
      if (signal.aborted || visibleDepartment.value !== current) return
      try {
        const response = await fetch(`/api/records/summary?${new URLSearchParams({ department: entry.id })}`, { signal, priority: 'low', credentials: 'same-origin' })
        if (response.ok) {
          const summary: RecordSummary = await response.json()
          if (!signal.aborted && visibleDepartment.value === current && summary.department === entry.id) {
            snapshots.set(entry.id, summary)
            saveDirectory(summary)
          }
        }
      } catch { /* 预取失败不影响当前部门或下一个摘要。 */ }
      scheduleNext()
    }
    if (window.requestIdleCallback) {
      const handle = window.requestIdleCallback(read)
      cancelIdle = () => window.cancelIdleCallback(handle)
    } else {
      const timer = setTimeout(read, 300)
      cancelIdle = () => clearTimeout(timer)
    }
  }
  scheduleNext()
}, { flush: 'post' })
let detailRequest = 0
let displayedScope: SellerPages | undefined
async function loadDetails(append = false) {
  if (append && (detailMoreLoading.value || detailLoading.value || detailNextOffset.value === null)) return
  const current = ++detailRequest
  if (!dialogOpen.value || !selectedSeller.value) return
  const pages = sellerPages(selectedSeller.value, logRange.value)
  const status = detailStatus.value, keyword = detailKeyword.value
  const cached = pages.peek(status, keyword)
  function show(page: NonNullable<typeof cached>) {
    logItems.value = page.items
    detailTotal.value = page.total
    detailCounts.value = page.counts
    detailMatchedTotal.value = page.matched
    detailNextOffset.value = page.next
    detailHasLoaded.value = true
  }
  if (displayedScope !== pages) {
    displayedScope = pages
    detailHasLoaded.value = false
    logItems.value = []
    detailTotal.value = detailMatchedTotal.value = 0
    detailCounts.value = {}
  }
  detailError.value = ''
  detailNextOffset.value = null
  if (cached) show(cached)
  else if (detailHasLoaded.value) {
    // 保留整个日期的统计和筛选按钮，但别把上一条件的行显示在新状态下。
    logItems.value = []
    detailMatchedTotal.value = 0
  }
  detailMoreLoading.value = append
  detailLoading.value = !append && cached?.revision !== pages.revision
  if (!append && !detailLoading.value) return
  try {
    const result = await pages.load(status, keyword, append)
    if (current === detailRequest && result) show(result)
  } catch {
    if (current === detailRequest) {
      retryAppend.value = append
      detailError.value = append ? '下一页读取未成功，已显示的日志仍保留。'
        : cached ? '日志更新未成功，保留上一次读取的结果。' : '日志读取未成功。'
    }
  } finally {
    if (current === detailRequest) detailLoading.value = detailMoreLoading.value = false
  }
}
function filterDetails(status: RecordStatusFilter, keyword: string) {
  detailStatus.value = status
  detailKeyword.value = keyword
}
watch([dialogOpen, selectedSeller, logRange, detailStatus, detailKeyword], ([open, seller, range], [wasOpen, previousSeller, previousRange]) => {
  const dialogOrSellerChanged = open !== wasOpen || seller !== previousSeller
  if ((dialogOrSellerChanged || range !== previousRange) && open && seller) sellerPages(seller, range).onOpen()
  if (dialogOrSellerChanged && (detailStatus.value !== '全部' || detailKeyword.value)) {
    detailStatus.value = '全部'
    detailKeyword.value = ''
    return
  }
  void loadDetails()
})

async function downloadTodaySeller(group: SellerGroup) {
  updateToday()
  await downloadRange(group, todayRange.value)
}
async function downloadRange(group: Pick<SellerGroup, 'id' | 'name'>, range: BusinessDateRange, scope = 'today') {
  const dept = department.value
  const key = downloadKey(group.id, scope, dept)
  if (downloads.value.has(key)) return
  downloads.value.add(key)
  downloadError.value = ''
  const name = departmentName.value
  try {
    const repeated = scope === 'dialog' && detailStatus.value === repeatedStatus
    const keyword = detailKeyword.value
    const all = await sellerDetails(group.id, range, dept)
    const items = repeated ? filterRecordItems(all, repeatedStatus, keyword) : all
    await downloadSellerExcel({ name: group.name, items, repeated }, name, range)
  } catch {
    if (department.value === dept) downloadError.value = 'Excel 下载未成功，请重试。'
  } finally { downloads.value.delete(key) }
}

let restoringFocus = false
function restoreFocus() {
  void nextTick(() => {
    restoringFocus = true
    opener?.isConnected && opener.focus()
    restoringFocus = false
  })
}

onMounted(() => {
  if (systemThemeQuery?.addEventListener) systemThemeQuery.addEventListener('change', updateSystemTheme)
  else systemThemeQuery?.addListener(updateSystemTheme)
  startLive()
  dayTimer = setInterval(updateToday, 30_000)
  document.addEventListener('visibilitychange', onVisibilityChange)
})
onUnmounted(() => {
  if (systemThemeQuery?.removeEventListener) systemThemeQuery.removeEventListener('change', updateSystemTheme)
  else systemThemeQuery?.removeListener(updateSystemTheme)
  stopLive()
  clearInterval(dayTimer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <div class="records-page" :class="themeClass">
    <div class="records-aura" aria-hidden="true"></div>
    <RecordsDots />
    <main class="records-shell">
      <header class="records-header motion-page">
        <div>
          <div class="records-title"><img class="records-mark" :src="repricingLogo" alt="" aria-hidden="true" /><h1>提价日志</h1></div>
        </div>
        <div class="records-header-end">
          <nav class="records-departments" aria-label="切换部门"><button v-for="entry in departments" :key="entry.id" type="button" :aria-pressed="department === entry.id" :class="{ active: department === entry.id }" aria-controls="records-list" @click="changeDepartment(entry.id)">{{ entry.name }}</button></nav>
          <div v-if="principal" class="records-account">
            <span class="records-account-name">{{ principal.display_name || principal.username }} · {{ roleLabel }}</span>
            <button type="button" class="records-account-action" @click="emit('logout')">退出</button>
          </div>
          <button type="button" class="records-theme-toggle" :aria-label="themeButtonLabel" :title="themeButtonLabel" @click="toggleTheme">
            <Transition name="records-theme-icon" mode="out-in">
              <Monitor v-if="themePreference === 'system'" key="monitor" aria-hidden="true" />
              <Sunny v-else-if="themePreference === 'dark'" key="sun" aria-hidden="true" />
              <Moon v-else key="moon" aria-hidden="true" />
            </Transition>
          </button>
        </div>
      </header>

      <div class="records-overview" aria-live="polite">
        <div>
          <strong>{{ departmentName }}</strong>
          <span v-if="data">今日 {{ sellerCount }} 位销售员，共 {{ data.today_total }} 条记录<span v-if="data.unassigned_today">，含待分配记录</span></span>
          <span v-if="refreshing" class="records-refreshing records-loading-status" role="status"><span class="records-loading-ring" aria-hidden="true"></span><span class="records-sr">更新中…</span></span>
        </div>
        <div v-if="data" class="records-counts"><span v-for="state in states" :key="state"><i :class="recordTone(state)"></i>{{ state === '不调价' ? '不调价' : state }} <b>{{ counts[state] }}</b></span></div>
      </div>
      <p v-if="error" class="records-error motion-reveal" role="alert"><strong>{{ data ? '更新未成功，以下保留最近读取的数据。' : '暂时无法读取记录。' }}</strong>{{ error }}。可切换部门或刷新页面，系统也会自动重试。</p>

      <p v-if="downloadError" class="records-error" role="alert">{{ downloadError }}</p>
      <section id="records-list" class="records-glass" :aria-busy="loading">
        <div class="records-panel-heading">
          <h2>销售员提价记录</h2>
          <div class="records-search" role="search">
            <input id="records-seller-search" ref="searchInput" v-model="sellerQuery"
              type="search" placeholder="搜索当前部门销售员" aria-label="搜索当前部门销售员" />
            <button type="button" class="records-download" aria-label="聚焦销售员搜索框" @click="searchInput?.focus()">
              <Search aria-hidden="true" />
            </button>
          </div>
        </div>
        <div v-if="loading" class="records-empty records-loading" role="status"><span class="records-loading-ring" aria-hidden="true"></span><h3>正在读取部门日志</h3><p>记录读取后会在这里展示。</p></div>
        <div v-else-if="!groups.length" class="records-empty motion-reveal"><h3>{{ data ? '暂无提价记录' : '记录暂未加载' }}</h3><p>{{ data ? '部门产生提价处理记录后，会按销售员展示在这里。' : '恢复连接后会自动重试。' }}</p></div>
        <div v-else-if="!visibleGroups.length" class="records-empty" role="status">
          <h3>未找到销售员</h3><p>请换一个姓名关键词。</p>
        </div>
        <table v-else class="records-table motion-reveal">
          <caption class="records-sr">{{ departmentName }}全部销售员提价记录，点击姓名查看本人详细日志</caption>
          <thead><tr><th scope="col">名字</th><th scope="col">最近已提价商品 / SKU</th><th scope="col">店铺 / 站点</th><th scope="col" title="算价选中的订单修正一次毛利，按原币展示">修正一次毛利</th><th scope="col">最近营销价变动</th><th scope="col">上传价</th><th scope="col">今日处理状态</th><th scope="col">最近更新</th></tr></thead>
          <tbody><tr v-for="(group, index) in visibleGroups" :key="group.id" class="records-person-row" :style="{ '--i': index }" :data-seller="group.id" @click="openSeller(group, $event)">
            <td class="records-person-cell"><button class="records-person-button" :aria-label="`查看${group.name}的全部${group.total}条提价日志`" aria-haspopup="dialog" @pointerenter="$event.pointerType === 'mouse' && !dialogOpen && prefetchSeller(group)" @focus="!restoringFocus && !dialogOpen && prefetchSeller(group)" @click.stop="openSeller(group, $event)"><span class="records-person-number" aria-hidden="true">{{ index + 1 }}</span><span><strong>{{ group.name }}</strong><small>共计{{ group.total }}条</small></span></button></td>
            <template v-if="group.latestPriced">
              <td class="records-product-cell"><strong>{{ group.latestPriced.key.sku || 'SKU 未记录' }}</strong><small>商品 {{ group.latestPriced.key.product_id || group.latestPriced.key.item_id || '未记录' }}</small></td>
              <td class="records-shop-cell"><strong>{{ group.latestPriced.shop_name || group.latestPriced.key.shop_id || '店铺未记录' }}</strong><small>{{ group.latestPriced.key.site }} / {{ group.latestPriced.key.platform }}</small></td>
              <td class="records-margin-cell"><span class="records-mobile-label">修正一次毛利</span><strong>{{ formatDecimal(group.latestPriced.first_margin?.amount ?? '未记录') }}</strong><small v-if="group.latestPriced.first_margin">{{ group.latestPriced.first_margin.currency }}</small></td>
              <td class="records-price-cell"><span class="records-mobile-label">最近营销价变动</span><div class="records-price-change"><span>{{ formatDecimal(group.latestPriced.decision?.current_actual ?? '未记录') }}</span><i aria-hidden="true">→</i><strong>{{ formatDecimal(group.latestPriced.execution?.actual_price ?? group.latestPriced.decision?.target_actual ?? '未记录') }}</strong></div><small>{{ group.latestPriced.decision?.trace.station_currency || '币种未记录' }}</small></td>
              <!-- 上传价只取本条记录的提交金额，不用建议价或回读价替代。 -->
              <td class="records-upload-cell"><span class="records-mobile-label">上传价</span><strong>{{ formatDecimal(group.latestPriced.execution?.uploaded_price ?? '未记录') }}</strong><small v-if="group.latestPriced.execution?.uploaded_price != null">{{ group.latestPriced.decision?.trace.station_currency || '币种未记录' }}</small></td>
            </template>
            <td v-else class="records-no-priced" colspan="5">暂无已提价记录</td>
            <td class="records-progress-cell"><div class="records-status-list"><template v-for="state in states" :key="state"><span v-if="group.counts[state]" class="records-status" :class="recordTone(state)"><i></i>{{ state }} {{ group.counts[state] }}</span></template><span v-if="!states.some(state => group.counts[state])" class="records-status neutral">当天无记录</span></div></td>
            <td class="records-time-cell"><div class="records-row-end"><time v-if="group.latestPriced?.display_time" :datetime="group.latestPriced.display_time">{{ timeLabel(group.latestPriced.display_time) }}</time><span v-else>—</span><button type="button" class="records-download" title="下载当日Excel" aria-label="下载当日Excel" :disabled="downloadBusy(group.id)" :aria-busy="downloadBusy(group.id)" @click.stop="downloadTodaySeller(group)"><span v-if="downloadBusy(group.id)" class="records-loading-ring" aria-hidden="true"></span><Download v-else aria-hidden="true" /></button></div></td>
          </tr></tbody>
        </table>
      </section>
    </main>

    <el-dialog v-model="dialogOpen" class="records-dialog" :class="themeClass" :modal-class="`records-overlay ${themeClass}`" :title="logTitle" width="min(1120px, calc(100vw - 32px))" align-center append-to-body @closed="restoreFocus">
      <template #header="{ close, titleId, titleClass }">
        <button type="button" class="records-log-close-handle" aria-label="关闭销售员提价日志" @click="close"></button>
        <div class="records-log-title">
          <h2 :id="titleId" :class="titleClass">{{ logTitle }}</h2>
          <div v-if="activeSeller" class="records-log-actions" role="group" aria-label="按北京时间的批次业务日期筛选和下载">
            <span class="records-log-date-label" title="按北京时间的批次业务日期筛选">业务日期</span>
            <div class="records-log-date-range">
              <el-date-picker type="date" aria-label="开始日期" :model-value="logRange.start"
                value-format="YYYY-MM-DD" :popper-class="`records-log-calendar ${themeClass}`" :clearable="false"
                :editable="false" :automatic-dropdown="false" :show-now="false"
                @update:model-value="changeLogDate('start', $event)" />
              <span aria-hidden="true">至</span>
              <el-date-picker type="date" aria-label="结束日期" :model-value="logRange.end"
                value-format="YYYY-MM-DD" :popper-class="`records-log-calendar ${themeClass}`" :clearable="false"
                :editable="false" :automatic-dropdown="false" :show-now="false"
                @update:model-value="changeLogDate('end', $event)" />
            </div>
            <button type="button" class="records-download records-log-download" :title="detailStatus === repeatedStatus ? '下载重复提价明细' : '下载所选日期的 Excel'" :aria-label="detailStatus === repeatedStatus ? '下载重复提价明细' : '下载所选日期的 Excel'"
              :disabled="downloadBusy(activeSeller.id, 'dialog')" :aria-busy="downloadBusy(activeSeller.id, 'dialog')" @click="downloadRange(activeSeller, logRange, 'dialog')"><span v-if="downloadBusy(activeSeller.id, 'dialog')" class="records-loading-ring" aria-hidden="true"></span><Download v-else aria-hidden="true" /></button>
          </div>
        </div>
        <p v-if="downloadError" class="records-error" role="alert">{{ downloadError }}</p>
      </template>
      <div class="records-detail-stage" :aria-busy="detailLoading">
        <div v-if="detailLoading && !detailHasLoaded" class="records-detail-placeholder" role="status">
          <p class="records-loading-status records-detail-loading"><span class="records-loading-ring" aria-hidden="true"></span>正在读取日志…</p>
          <div v-for="row in 3" :key="row" class="records-detail-skeleton" aria-hidden="true"><span></span><span></span><span></span></div>
        </div>
        <span v-else-if="detailLoading" class="records-detail-updating records-loading-status" role="status"><span class="records-loading-ring" aria-hidden="true"></span>正在更新日志…</span>
        <p v-if="detailError" class="records-error" role="alert">{{ detailError }} <button type="button" @click="loadDetails(retryAppend)">重试</button></p>
        <SellerRecordLogs v-if="activeSeller" v-show="detailHasLoaded" :key="[department, activeSeller.id, logRange.start, logRange.end].join('|')" :items="logItems"
          :total="detailTotal" :counts="detailCounts" :matched-total="detailMatchedTotal"
          :status="detailStatus" :keyword="detailKeyword" :has-more="dialogOpen && !detailError && detailNextOffset !== null" :read-error="!!detailError"
          :loading-more="detailMoreLoading || detailLoading" @filter="filterDetails" @more="loadDetails(true)"
          :empty-message="logRange.start === logRange.end ? '当天无记录。' : '所选日期范围内没有记录。'" />
      </div>
    </el-dialog>
  </div>
</template>
