<script setup lang="ts">
import { computed, ref, watch, watchPostEffect } from 'vue'
import { Search } from '@element-plus/icons-vue'
import { formatDecimal } from './decimal-display.ts'
import { timeLabel } from './api'
import SkuPriceReferenceView from './SkuPriceReference.vue'
import RecordIdCopy from './RecordIdCopy.vue'
import { repeatedStatus, recordPrice, recordTone, recordStatusLabel, recordDisplayStates, countRecordStatuses,
  changeLabel, isPositiveChange, isNegativeAmount, filterRecordItems, stagePriceLabel, recordStageLabel, recordStateReason,
  type RecordStatusFilter, type RecordItem } from './records-model'

const props = defineProps<{ items: RecordItem[]; emptyMessage: string;
  total?: number; counts?: Partial<Record<RecordStatusFilter, number>>; matchedTotal?: number;
  status?: RecordStatusFilter; keyword?: string; hasMore?: boolean; loadingMore?: boolean; readError?: boolean }>()
const emit = defineEmits<{ filter: [status: RecordStatusFilter, keyword: string]; more: [] }>()

const statusFilter = computed(() => props.status ?? '全部')
const keyword = computed(() => props.keyword ?? '')

function uploadedPriceLabel(column: string | null | undefined) {
  if (column === '税前价格') return '上传税前价'
  if (column === '税后价格') return '上传税后价'
  return '系统上传价'
}
const statuses = ['全部', ...recordDisplayStates] as const
// 分页时数字来自后端完整日期范围，不以当前十条重新统计。
const counts = computed(() => props.counts ?? countRecordStatuses(props.items))
const visibleItems = computed(() => props.total !== undefined ? props.items : filterRecordItems(props.items, statusFilter.value, keyword.value))

const list = ref<HTMLElement | null>(null)
watch([statusFilter, keyword], () => list.value?.scrollTo({ top: 0, behavior: 'instant' }), { flush: 'post' })
const listEnd = ref<HTMLElement | null>(null)
watchPostEffect(onCleanup => {
  const root = list.value, end = listEnd.value
  if (!root || !end || !props.hasMore || props.loadingMore) return
  const status = statusFilter.value, query = keyword.value
  let active = true
  const observer = new IntersectionObserver(entries => {
    if (active && status === statusFilter.value && query === keyword.value && props.hasMore && !props.loadingMore
      && root.clientHeight && document.visibilityState === 'visible' && entries.some(entry => entry.isIntersecting)) emit('more')
  }, { root, rootMargin: '0px 0px 420px' })
  observer.observe(end)
  onCleanup(() => { active = false; observer.disconnect() })
})
</script>

<template>
  <div class="records-log-scope">
    <div class="records-log-filter" role="group" aria-label="日志筛选">
      <div class="records-log-states">
        <button v-for="state in statuses" :key="state" type="button"
          :aria-pressed="statusFilter === state"
          :class="{ active: statusFilter === state }"
          @click="emit('filter', state, keyword)"><i v-if="state !== '全部'" class="records-log-filter-dot" :class="recordTone(state)" aria-hidden="true"></i>{{ state }} <span class="records-log-filter-count">{{ state === '全部' ? (total ?? items.length) : (counts[state] ?? 0) }}</span></button>
        <button type="button" :aria-pressed="statusFilter === repeatedStatus" :class="{ active: statusFilter === repeatedStatus }"
          @click="emit('filter', repeatedStatus, keyword)">{{ repeatedStatus }}</button>
      </div>
      <div class="records-log-search" role="search">
        <input :value="keyword" type="search"
          placeholder="搜索 SKU / 商品 / 店铺" aria-label="按SKU、商品或店铺筛选日志"
          @input="emit('filter', statusFilter, ($event.target as HTMLInputElement).value)"
          @keydown.esc="emit('filter', statusFilter, '')" />
        <Search aria-hidden="true" class="records-log-search-icon" />
      </div>
    </div>

    <div ref="list" class="records-log-list" tabindex="0" aria-label="所选日期的提价日志，可滚动查看">
      <article v-for="item in visibleItems" :key="item.id" class="records-log" :data-record-id="item.id">
        <header class="records-log-heading">
          <div>
            <h3><RecordIdCopy v-if="item.key.sku" :value="item.key.sku" label="SKU" /><template v-else>SKU 未记录</template></h3>
            <p><RecordIdCopy v-if="item.shop_name || item.key.shop_id" :value="item.shop_name || item.key.shop_id"
              label="店铺" :show-icon="false" inline /><span> / {{ item.key.site }}</span></p>
            <!-- key.item_id 是规范身份中的具体商品 ID；不拿产品 ID 或主 SKU 补齐，缺失只影响展示。 -->
            <p><RecordIdCopy v-if="item.key.item_id" :value="item.key.item_id" label="商品ID" prefix="商品ID：" :show-icon="false" /><template v-else>商品ID：—</template></p>
            <p v-if="item.repeatCount && item.repeatCount !== item.historical_success_count">所选日期内成功提价 {{ item.repeatCount }} 次</p>
            <p><RecordIdCopy v-if="item.key.product_id" :value="item.key.product_id" label="产品ID" prefix="产品ID：" :show-icon="false" /><template v-else>产品ID：—</template></p>
          </div>
        </header>

        <dl class="records-log-stages" aria-label="毛利与价格明细">
          <!-- first_margin 只投影唯一匹配的 ERP 订单级「修正一次毛利」原金额及原币；无证据不使用单件亏损或在线利润替代。 -->
          <div class="records-stage-field" data-field="first-margin">
            <dt>修正一次毛利</dt>
            <dd><strong :class="{ 'records-value-red': isNegativeAmount(item.first_margin?.amount) }">{{ item.first_margin ? `${formatDecimal(item.first_margin.amount)} ${item.first_margin.currency}` : '未记录' }}</strong></dd>
          </div>
          <!-- 三环节由后端按保存金额与当日汇率算好；这里只展示已保存价格，不重算增幅。 -->
          <template v-if="item.decision?.stages">
            <div v-for="stage in item.decision.stages.rows" :key="stage.key" :data-stage="stage.key" class="records-stage-field">
              <dt>{{ recordStageLabel(stage) }}</dt>
              <dd><strong :class="{ 'records-value-red': stage.key === 'original' && stage.price != null }">{{ stagePriceLabel(stage, item.decision.stages.currency) }}</strong></dd>
            </div>
          </template>
          <!-- 不调价且没有阶段证据时只显示字段名称，不能把历史两价或差额冒充补亏与利润校验结果。 -->
          <template v-else-if="item.status === '不调价'">
            <div class="records-stage-field"><dt>原营销价</dt><dd><strong :class="{ 'records-value-red': item.decision?.current_actual != null }">{{ recordPrice(item.decision?.current_actual, item) }}</strong></dd></div>
            <div class="records-stage-field"><dt>需补亏损</dt><dd><strong>未记录</strong></dd></div>
            <div class="records-stage-field"><dt>利润校验变动</dt><dd><strong>未记录</strong></dd></div>
          </template>
          <!-- 其他没有三环节证据的记录保留原两价和变动，不补造中间环节。 -->
          <template v-else>
            <div class="records-stage-field"><dt>调整前实际价</dt><dd><strong>{{ recordPrice(item.decision?.current_actual, item) }}</strong></dd></div>
            <div class="records-stage-field records-log-target"><dt>价格变动</dt><dd :class="{ 'records-change-up': isPositiveChange(item) }">{{ changeLabel(item) }}</dd></div>
            <div class="records-stage-field"><dt>目标实际价</dt><dd><strong>{{ recordPrice(item.decision?.target_actual, item) }}</strong></dd></div>
          </template>
          <!-- 上传金额和税价口径来自同一条已保存的执行请求。 -->
          <div class="records-stage-field" data-field="uploaded-price">
            <dt>{{ uploadedPriceLabel(item.execution?.upload_column) }}</dt>
            <dd><strong>{{ recordPrice(item.execution?.uploaded_price, item) }}</strong></dd>
          </div>
          <div class="records-stage-field" data-field="updated-time">
            <dt>最近更新</dt>
            <dd class="records-log-time"><time v-if="item.display_time" :datetime="item.display_time">{{ timeLabel(item.display_time) }}</time><span v-else>—</span></dd>
          </div>
        </dl>

        <!-- 执行状态独立占最右列，不与上传价堆叠；请求金额不等同于受理或实际生效。 -->
        <div class="records-log-state" aria-label="执行状态">
          <div class="records-log-state-heading">
            <span class="records-status" :class="recordTone(recordStatusLabel(item))"><i></i>{{ recordStatusLabel(item) }}</span>
            <span v-if="item.historical_success_count != null" class="records-log-history-count">历史提价 {{ item.historical_success_count }} 次</span>
          </div>
          <p class="records-log-reason">{{ recordStateReason(item) }}</p>
        </div>
        <SkuPriceReferenceView :reference="item.decision?.sku_price_reference" :price-limit="item.decision?.price_limit" />
      </article>
      <p v-if="!visibleItems.length && !loadingMore && !readError" class="records-log-empty" role="status">
        {{ (total ?? items.length) ? '当前筛选没有匹配的日志，可更换筛选日期。' : emptyMessage }}
      </p>
      <div v-if="items.length" ref="listEnd" class="records-log-pagination">
        <span>已显示 {{ items.length }} / {{ matchedTotal ?? items.length }} 条</span>
        <span v-if="hasMore" role="status">{{ loadingMore ? '正在加载…' : '滚动到底部继续查看' }}</span>
      </div>
    </div>
  </div>
</template>
