<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onActivated, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import http from '../api/client'
import PreviewDialog from '../components/PreviewDialog.vue'
import { useResponsive } from '../composables/useResponsive'

const route = useRoute()
const router = useRouter()
const { isCompact } = useResponsive()

const loading = ref(false)
const data = ref<any>({ as_of: '', summary: { todo_counts: {} }, contracts: [], todos: [], closed_todos: [], note: '' })

const mainTab = ref<'todos' | 'contracts'>('todos')
const todoKind = ref<'all' | 'review' | 'missing' | 'due' | 'discrepancy' | 'closed'>('all')
const q = ref('')
const statusFilter = ref('')
const directionFilter = ref('')
const asOf = ref('')

const previewOpen = ref(false)
const previewId = ref<number | null>(null)
const previewIds = ref<number[]>([])

const detailOpen = ref(false)
const activeContract = ref<any>(null)

const uploadEl = ref<HTMLInputElement>()
const uploadTargetTodo = ref<any>(null)
const uploading = ref(false)
const rechecking = ref(false)

const summary = computed(() => data.value?.summary || {})
const todoCounts = computed(() => summary.value?.todo_counts || {})

const visibleTodos = computed(() => {
  const src = todoKind.value === 'closed' ? (data.value.closed_todos || []) : (data.value.todos || [])
  return src.filter((t: any) => {
    if (todoKind.value !== 'all' && todoKind.value !== 'closed' && t.kind !== todoKind.value) return false
    if (q.value.trim()) {
      const kw = q.value.trim().toLowerCase()
      const hay = `${t.contract_no || ''} ${t.counterparty || ''} ${t.title || ''} ${t.detail || ''}`.toLowerCase()
      if (!hay.includes(kw)) return false
    }
    return true
  })
})

function syncRouteQuery() {
  const tab = String(route.query.tab || '')
  const kind = String(route.query.kind || '')
  if (tab === 'contracts' || tab === 'todos') mainTab.value = tab
  if (['all', 'review', 'missing', 'due', 'discrepancy', 'closed'].includes(kind)) {
    mainTab.value = 'todos'
    todoKind.value = kind as any
  }
}

async function load() {
  loading.value = true
  try {
    data.value = await http.get('/workspace/overview', {
      params: {
        q: q.value.trim(),
        status: statusFilter.value,
        direction: directionFilter.value,
        as_of: asOf.value.trim(),
        include_closed: true,
      },
    })
    if (activeContract.value) {
      const refreshed = (data.value.contracts || []).find((c: any) => c.scope_key === activeContract.value.scope_key)
      if (refreshed) activeContract.value = refreshed
    }
  } finally {
    loading.value = false
  }
}

const money = (v: number | null | undefined) =>
  v === null || v === undefined
    ? '—'
    : Number(v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

function dirCn(d: string) {
  return ({ sale: '销售', purchase: '采购', mixed: '购销一体' } as Record<string, string>)[d] || '未知'
}

function fmtQtys(list?: any[]) {
  if (!list || !list.length) return '—'
  return list.map((x: any) => `${x.value}${x.unit || ''}`).join(' + ')
}

function dueTagType(status: string) {
  if (status === 'overdue') return 'danger'
  if (status === 'due_soon') return 'warning'
  if (status === 'settled') return 'success'
  return 'info'
}

function dueLabel(c: any) {
  if (c.due_status === 'overdue') return `逾期 ${c.overdue_days} 天`
  if (c.due_status === 'due_soon') return c.days_left === 0 ? '今日到期' : `${c.days_left} 天后到期`
  if (c.due_status === 'settled') return '已结清'
  if (c.due_status === 'not_due') return `余 ${c.days_left} 天`
  return '未设账期'
}

function sevType(s: string) {
  return s === 'error' ? 'danger' : s === 'warn' ? 'warning' : 'info'
}

function kindType(k: string) {
  if (k === 'due') return 'danger'
  if (k === 'missing') return 'warning'
  if (k === 'review') return ''
  return 'info'
}

function openDoc(docId: number, ids?: number[]) {
  previewId.value = docId
  previewIds.value = ids && ids.length ? ids : [docId]
  previewOpen.value = true
}

function openContractDetail(c: any) {
  activeContract.value = c
  detailOpen.value = true
}

async function editTermDays(c: any) {
  if (!c.bundle_id) {
    ElMessage.info('该合同尚未生成业务包，请先在文档归集建立业务包后再设置账期')
    return
  }
  const { value } = await ElMessageBox.prompt(
    '请输入合同账期天数（0 表示清空并使用台账/系统默认账期）',
    `设置账期 · ${c.contract_no}`,
    { inputValue: String(c.term_days || 0), inputPattern: /^\d{1,4}$/, inputErrorMessage: '请输入 0~3650 的整数天数' },
  )
  const days = Number(value)
  await http.patch(`/workspace/bundles/${c.bundle_id}/term`, { term_days: days })
  ElMessage.success(days > 0 ? `账期已更新为 ${days} 天` : '已恢复默认账期口径')
  await load()
}

async function recheckTodo(t: any) {
  rechecking.value = true
  try {
    const r: any = await http.post('/workspace/todos/recheck', {
      todo_key: t.todo_key,
      as_of: asOf.value.trim(),
    })
    if (r.closed) {
      ElMessage.success(r.message || '复核通过，待办已关闭')
    } else {
      ElMessage.warning(r.message || '暂未满足关闭条件')
    }
    await load()
  } finally {
    rechecking.value = false
  }
}

async function recheckVisible() {
  const keys = visibleTodos.value.filter((t: any) => t.status === 'open').map((t: any) => t.todo_key)
  if (!keys.length) {
    ElMessage.info('当前没有可复核的未关闭待办')
    return
  }
  rechecking.value = true
  try {
    const r: any = await http.post('/workspace/todos/recheck', { todo_keys: keys, as_of: asOf.value.trim() })
    const closedCount = (r.results || []).filter((x: any) => x.closed).length
    ElMessage.success(`批量复核完成：${closedCount} 条已关闭，${keys.length - closedCount} 条仍需处理`)
    await load()
  } finally {
    rechecking.value = false
  }
}

async function closeTodoManual(t: any) {
  const { value } = await ElMessageBox.prompt(
    '请输入关闭说明（如：已确认豁免或线下特殊处理；若后续相关单据/金额发生变化将自动重开）',
    '手动关闭待办',
    { inputValue: '', inputPlaceholder: '关闭说明' },
  )
  await http.post('/workspace/todos/close', {
    todo_key: t.todo_key,
    note: value || '人工确认关闭',
    as_of: asOf.value.trim(),
  })
  ElMessage.success('待办已关闭')
  await load()
}

async function reopenTodo(t: any) {
  await http.post('/workspace/todos/reopen', { todo_key: t.todo_key })
  ElMessage.success('已重新打开')
  await load()
}

function triggerUploadForTodo(t: any) {
  uploadTargetTodo.value = t
  uploadEl.value?.click()
}

async function waitJobArchivedIds(jobId: number): Promise<number[]> {
  for (let i = 0; i < 400; i++) {
    const j: any = await http.get(`/processing/jobs/${jobId}`)
    if (j.status !== 'running') break
    await new Promise((r) => setTimeout(r, 250))
  }
  const docs: any = await http.get(`/processing/jobs/${jobId}/documents`)
  return (docs || []).filter((d: any) => d.status === 'archived').map((d: any) => d.id)
}

async function onUploadFiles(e: Event) {
  const input = e.target as HTMLInputElement
  const files = Array.from(input.files || [])
  input.value = ''
  const target = uploadTargetTodo.value
  if (!files.length || !target) return
  uploading.value = true
  try {
    const fd = new FormData()
    fd.append('todo_key', target.todo_key)
    fd.append('role', target.required_role || '')
    files.forEach((f) => fd.append('files', f))
    const r: any = await http.post('/workspace/todos/upload', fd)
    if (!r.job_id) {
      ElMessage.warning('没有可识别的有效文件')
      return
    }
    const archivedIds = await waitJobArchivedIds(r.job_id)
    if (archivedIds.length && target.bundle_id) {
      await http.post(`/bundles/${target.bundle_id}/items`, {
        document_ids: archivedIds,
        role: target.required_role || undefined,
      })
    }
    const chk: any = await http.post('/workspace/todos/recheck', {
      todo_key: target.todo_key,
      as_of: asOf.value.trim(),
    })
    if (chk.closed) {
      ElMessage.success(chk.message || '补件归档并复核关闭成功')
    } else if (archivedIds.length) {
      ElMessage.info(chk.message || '已归档补件，请核对是否仍差额或缺件')
    } else {
      ElMessage.info('文件已入库进入审核队列，请先在「人工审核」确认后再复核')
    }
    await load()
  } finally {
    uploading.value = false
  }
}

async function exportContracts(fmt: 'xlsx' | 'csv') {
  const blob: any = await http.get('/workspace/contracts/export', {
    params: {
      fmt,
      q: q.value.trim(),
      status: statusFilter.value,
      direction: directionFilter.value,
      as_of: asOf.value.trim(),
    },
    responseType: 'blob',
  })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `合同进度台账.${fmt}`
  a.click()
  URL.revokeObjectURL(url)
}

onMounted(() => {
  syncRouteQuery()
  load()
})
onActivated(() => {
  syncRouteQuery()
  load()
})
</script>

<template>
  <div class="ws">
    <div class="kpi-grid">
      <el-card class="page-card" :body-style="{ padding: '14px 16px' }">
        <div class="kpi-label">工作台待办</div>
        <div class="kpi-num">{{ todoCounts.total_open ?? 0 }}</div>
        <div class="hint muted">
          待审 {{ todoCounts.review ?? 0 }} · 缺件 {{ todoCounts.missing ?? 0 }} · 到期 {{ todoCounts.due ?? 0 }} · 差额 {{ todoCounts.discrepancy ?? 0 }}
        </div>
      </el-card>
      <el-card class="page-card" :body-style="{ padding: '14px 16px' }">
        <div class="kpi-label">跟踪合同</div>
        <div class="kpi-num">{{ summary.contract_count ?? 0 }}</div>
        <div class="hint muted">
          已完成 {{ summary.completed_count ?? 0 }} · 缺件 {{ summary.missing_contract_count ?? 0 }}
        </div>
      </el-card>
      <el-card class="page-card" :body-style="{ padding: '14px 16px' }">
        <div class="kpi-label">账期与逾期</div>
        <div class="kpi-num" :class="{ 'bad-num': (summary.overdue_count ?? 0) > 0 }">
          {{ summary.overdue_count ?? 0 }}
        </div>
        <div class="hint muted">
          已逾期 {{ summary.overdue_count ?? 0 }} · 7天内到期 {{ summary.due_soon_count ?? 0 }}（基准 {{ data.as_of }}）
        </div>
      </el-card>
      <el-card class="page-card" :body-style="{ padding: '14px 16px' }">
        <div class="kpi-label">未结清差额合计</div>
        <div class="kpi-num">{{ money(summary.total_outstanding_amount) }}</div>
        <div class="hint muted">
          依据额 {{ money(summary.total_due_amount) }} · 已收付 {{ money(summary.total_paid_amount) }}
        </div>
      </el-card>
    </div>

    <el-card class="page-card toolbar-card">
      <div class="toolbar">
        <el-input v-model="q" placeholder="搜合同号 / 对方单位 / 待办" clearable style="width: 220px"
                  @keyup.enter="load" @clear="load" />
        <el-select v-model="directionFilter" placeholder="全部方向" clearable style="width: 112px" @change="load">
          <el-option label="销售" value="sale" />
          <el-option label="采购" value="purchase" />
        </el-select>
        <el-select v-model="statusFilter" placeholder="全部进度" clearable style="width: 124px" @change="load">
          <el-option label="已逾期" value="overdue" />
          <el-option label="有缺件" value="missing" />
          <el-option label="需关注" value="attention" />
          <el-option label="进行中" value="in_progress" />
          <el-option label="已完成" value="completed" />
        </el-select>
        <el-input v-model="asOf" placeholder="基准日 YYYY-MM-DD" clearable style="width: 158px"
                  @keyup.enter="load" @clear="load" />
        <div class="grow" />
        <el-button :loading="loading" @click="load">刷新</el-button>
        <el-button @click="exportContracts('xlsx')">导出进度 Excel</el-button>
        <el-button @click="exportContracts('csv')">CSV</el-button>
      </div>
    </el-card>

    <el-card class="page-card">
      <el-tabs v-model="mainTab">
        <el-tab-pane :label="`工作台待办（${todoCounts.total_open ?? 0}）`" name="todos">
          <div class="todo-bar">
            <el-radio-group v-model="todoKind" size="small">
              <el-radio-button value="all">全部（{{ todoCounts.total_open ?? 0 }}）</el-radio-button>
              <el-radio-button value="review">待审核（{{ todoCounts.review ?? 0 }}）</el-radio-button>
              <el-radio-button value="missing">缺件（{{ todoCounts.missing ?? 0 }}）</el-radio-button>
              <el-radio-button value="due">到期（{{ todoCounts.due ?? 0 }}）</el-radio-button>
              <el-radio-button value="discrepancy">差额（{{ todoCounts.discrepancy ?? 0 }}）</el-radio-button>
              <el-radio-button value="closed">已关闭（{{ todoCounts.closed ?? 0 }}）</el-radio-button>
            </el-radio-group>
            <div class="grow" />
            <el-button v-if="todoKind !== 'closed'" size="small" type="primary" plain
                       :loading="rechecking" @click="recheckVisible">
              批量复核当前待办
            </el-button>
          </div>

          <el-table :data="visibleTodos" v-loading="loading || uploading" size="small" empty-text="暂无待办事项">
            <el-table-column label="类型" width="110">
              <template #default="{ row }">
                <div class="tag-col">
                  <el-tag size="small" :type="kindType(row.kind)">{{ row.kind_label }}</el-tag>
                  <el-tag v-if="row.reopened" size="small" type="danger" effect="plain">已重开</el-tag>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="合同 / 事项" min-width="200">
              <template #default="{ row }">
                <div class="cell-strong">
                  <el-tag size="small" :type="sevType(row.severity)" effect="dot" style="margin-right: 6px" />
                  {{ row.title }}
                </div>
                <div class="hint muted">
                  {{ row.counterparty || '未识别对方单位' }}
                  <span v-if="row.last_note && row.status === 'open'"> · {{ row.last_note }}</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="详情与依据" min-width="240">
              <template #default="{ row }">
                <div>{{ row.detail }}</div>
                <div v-if="row.field || row.due_date" class="hint muted">
                  <span v-if="row.field">字段：{{ row.field }}</span>
                  <span v-if="row.due_date"> · 到期日：{{ row.due_date }}</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="涉及金额" width="120" align="right">
              <template #default="{ row }">
                <span class="mono">{{ money(row.gap_amount) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="原件" width="90">
              <template #default="{ row }">
                <el-button v-if="row.document_id" link type="primary" size="small"
                           @click="openDoc(row.document_id, row.doc_ids)">
                  查看({{ (row.doc_ids || []).length || 1 }})
                </el-button>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="260" fixed="right">
              <template #default="{ row }">
                <div class="row-ops">
                  <template v-if="row.status === 'open'">
                    <el-button v-if="row.kind === 'review'" size="small" type="primary" plain
                               @click="router.push('/review')">去审核</el-button>
                    <el-button v-if="row.kind === 'missing' || row.kind === 'due' || row.code === 'payment_gap'"
                               size="small" type="primary" plain @click="triggerUploadForTodo(row)">
                      上传补件
                    </el-button>
                    <el-button v-if="row.bundle_id" size="small" link
                               @click="router.push({ path: '/bundles', query: { cno: row.contract_no } })">
                      业务包
                    </el-button>
                    <el-button size="small" type="success" plain :loading="rechecking"
                               @click="recheckTodo(row)">
                      复核关闭
                    </el-button>
                    <el-button size="small" link @click="closeTodoManual(row)">忽略</el-button>
                  </template>
                  <template v-else>
                    <el-tag size="small" type="success">
                      {{ row.closed_mode === 'recheck' ? '复核关闭' : '手动关闭' }}
                    </el-tag>
                    <el-button size="small" link type="primary" @click="reopenTodo(row)">重新打开</el-button>
                  </template>
                </div>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>

        <el-tab-pane :label="`合同进度（${data.contracts?.length ?? 0}）`" name="contracts">
          <el-table :data="data.contracts || []" v-loading="loading" size="small" empty-text="暂无已归档合同">
            <el-table-column label="合同 / 主体" min-width="210">
              <template #default="{ row }">
                <div class="cell-strong">
                  <el-tag size="small" :type="row.direction === 'sale' ? 'success' : row.direction === 'purchase' ? 'warning' : 'info'">
                    {{ dirCn(row.direction) }}
                  </el-tag>
                  <span style="margin-left: 6px">{{ row.contract_no }}</span>
                  <el-tag v-if="row.same_no_diff_party" size="small" type="warning" effect="plain" style="margin-left: 4px">
                    同号多主体
                  </el-tag>
                </div>
                <div class="hint muted">{{ row.counterparty || '未识别对方单位' }} · 签订 {{ row.sign_date || '—' }}</div>
              </template>
            </el-table-column>

            <el-table-column label="约定量 / 履约量" min-width="190">
              <template #default="{ row }">
                <div class="hint">约定：{{ fmtQtys(row.contract_quantities) }}</div>
                <div class="hint">履约：{{ fmtQtys(row.delivery_quantities) }}（{{ row.delivery_batches }} 批）</div>
                <el-progress v-if="row.delivery_progress?.pct != null"
                             :percentage="Math.min(100, Math.round(row.delivery_progress.pct))"
                             :status="row.delivery_progress.state === 'complete' ? 'success' : undefined"
                             :stroke-width="6" style="margin-top: 4px" />
                <div v-else-if="row.delivery_progress?.state === 'unit_mismatch'" class="hint muted">
                  单位口径不同，保留各自统计
                </div>
              </template>
            </el-table-column>

            <el-table-column label="结算与开票" min-width="175">
              <template #default="{ row }">
                <div class="hint">合同：<span class="mono">{{ money(row.contract_amount) }}</span></div>
                <div class="hint">结算：<span class="mono">{{ money(row.settled_amount) }}</span></div>
                <div class="hint">
                  开票：<span class="mono">{{ money(row.invoiced_amount) }}</span>
                  <span v-if="row.invoice_pct != null" class="muted">（{{ row.invoice_pct }}%）</span>
                </div>
              </template>
            </el-table-column>

            <el-table-column label="收付进度" min-width="190">
              <template #default="{ row }">
                <div class="hint">
                  已收付：<span class="mono">{{ money(row.net_paid) }}</span> / <span class="mono">{{ money(row.due_amount) }}</span>
                  <el-tag v-if="row.is_estimated" size="small" type="warning" effect="plain" style="margin-left: 4px">合同估算</el-tag>
                </div>
                <div class="hint">
                  未结清：<span class="mono" :class="{ 'bad-num': (row.outstanding_amount || 0) > 1 }">{{ money(row.outstanding_amount) }}</span>
                  <span class="muted">（{{ row.payment_batches }} 笔）</span>
                </div>
                <el-progress v-if="row.payment_pct != null"
                             :percentage="Math.min(100, Math.round(row.payment_pct))"
                             :status="row.payment_state === 'settled' ? 'success' : row.due_status === 'overdue' ? 'exception' : undefined"
                             :stroke-width="6" style="margin-top: 4px" />
              </template>
            </el-table-column>

            <el-table-column label="账期与到期" min-width="150">
              <template #default="{ row }">
                <div>
                  <el-tag size="small" :type="dueTagType(row.due_status)">{{ dueLabel(row) }}</el-tag>
                </div>
                <div class="hint muted" style="margin-top: 4px">
                  账期 {{ row.term_days ? `${row.term_days} 天` : '未设' }}
                  <span v-if="row.due_date"> · {{ row.due_date }}</span>
                </div>
                <el-button link size="small" type="primary" @click="editTermDays(row)">设账期</el-button>
              </template>
            </el-table-column>

            <el-table-column label="缺件 / 待办" min-width="150">
              <template #default="{ row }">
                <div v-if="row.missing_roles?.length" class="tag-wrap">
                  <el-tag v-for="m in row.missing_roles" :key="m" size="small" type="danger">缺{{ m }}</el-tag>
                </div>
                <el-tag v-else-if="row.completeness_need" size="small" type="success">单据齐备</el-tag>
                <div v-if="row.review_doc_ids?.length" class="hint" style="margin-top: 4px">
                  <el-tag size="small" type="warning">{{ row.review_doc_ids.length }} 份待审核</el-tag>
                </div>
                <div v-if="row.open_todo_count" class="hint muted" style="margin-top: 2px">
                  待办 {{ row.open_todo_count }} 项
                </div>
              </template>
            </el-table-column>

            <el-table-column label="操作" width="140" fixed="right">
              <template #default="{ row }">
                <el-button link type="primary" size="small" @click="openContractDetail(row)">明细</el-button>
                <el-button v-if="row.bundle_id" link size="small"
                           @click="router.push({ path: '/bundles', query: { cno: row.contract_no } })">
                  业务包
                </el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>
      </el-tabs>

      <div class="hint muted" style="margin-top: 10px">{{ data.note }}</div>
    </el-card>

    <input ref="uploadEl" type="file" multiple hidden @change="onUploadFiles" />

    <el-drawer v-model="detailOpen" :title="activeContract ? `合同进度明细 · ${activeContract.contract_no}` : '合同明细'"
               :size="isCompact() ? '95%' : '660px'">
      <template v-if="activeContract">
        <div class="drawer-meta">
          <div><span>对方单位：</span><b>{{ activeContract.counterparty || '—' }}</b></div>
          <div><span>计算依据：</span><b>{{ activeContract.due_basis_label }}</b></div>
          <div><span>账期 / 到期：</span><b>{{ activeContract.term_days ? `${activeContract.term_days}天` : '未设' }} / {{ activeContract.due_date || '—' }}</b></div>
          <div><span>约定量 vs 履约量：</span><b>{{ fmtQtys(activeContract.contract_quantities) }} → {{ fmtQtys(activeContract.delivery_quantities) }}</b></div>
        </div>

        <div v-for="(label, key) in ({
          contracts: '合同原件',
          deliveries: '履约单据（出货/入库/提货）',
          settlements: '结算单据',
          invoices: '发票',
          payments: '收付款凭证（含退款）',
        })" :key="key" class="stage-sec">
          <div class="stage-head">{{ label }}（{{ activeContract.docs_by_stage?.[key]?.length || 0 }}）</div>
          <el-table v-if="activeContract.docs_by_stage?.[key]?.length"
                    :data="activeContract.docs_by_stage[key]" size="small">
            <el-table-column prop="filename" label="文件名" show-overflow-tooltip />
            <el-table-column prop="doc_date" label="日期" width="102" />
            <el-table-column label="数量" width="96">
              <template #default="{ row }">
                {{ row.quantity ? `${row.quantity}${row.quantity_unit || ''}` : '—' }}
              </template>
            </el-table-column>
            <el-table-column label="金额" width="110" align="right">
              <template #default="{ row }">
                <span class="mono">{{ money(row.signed_amount ?? row.amount) }}</span>
                <el-tag v-if="row.is_refund" size="small" type="danger">退款</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="原件" width="66">
              <template #default="{ row }">
                <el-button link type="primary" size="small"
                           @click="openDoc(row.document_id, activeContract.doc_ids)">
                  预览
                </el-button>
              </template>
            </el-table-column>
          </el-table>
          <div v-else class="hint muted">暂无</div>
        </div>
      </template>
    </el-drawer>

    <PreviewDialog v-model="previewOpen" v-model:doc-id="previewId" :ids="previewIds" title="原件预览" />
  </div>
</template>

<style scoped>
.ws { display: flex; flex-direction: column; gap: 14px; }
.kpi-grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); }
.kpi-label { font-size: 12px; color: var(--el-text-color-secondary); }
.kpi-num { font-size: 24px; font-weight: 700; margin: 4px 0; }
.bad-num { color: var(--el-color-danger); }
.toolbar { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.todo-bar { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; }
.grow { flex: 1 1 auto; }
.cell-strong { font-weight: 600; }
.tag-col, .tag-wrap { display: flex; gap: 4px; flex-wrap: wrap; }
.row-ops { display: flex; gap: 4px; flex-wrap: wrap; align-items: center; }
.drawer-meta { display: grid; grid-template-columns: 1fr 1fr; gap: 8px 14px; font-size: 13px; margin-bottom: 14px;
  padding: 10px 12px; border-radius: 10px; background: var(--df-surface-2); }
.drawer-meta span { color: var(--el-text-color-secondary); }
.stage-sec { margin-top: 14px; }
.stage-head { font-size: 13px; font-weight: 700; margin-bottom: 6px; }
</style>
