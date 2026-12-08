<script setup lang="ts">
import { Check, CopyDocument, Document, FolderOpened, OfficeBuilding, Refresh, Search, View } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import http, { desktop } from '../api/client'
import PreviewDialog from '../components/PreviewDialog.vue'

interface QuickTag { label: string; query: string }
interface Candidate { id: number; standard_name: string; aliases: string[]; role: string }
interface EvidenceDoc {
  id: number
  file_name: string
  doc_type: string
  status: string
  is_stamped: boolean
  counterparty: string
  contract_no: string
  biz_date: string
  amount: number
  file_exists: boolean
  snippet: string
}
interface CompanyItem {
  id: number
  standard_name: string
  aliases: string[]
  aliases_text: string
  role: string
  source: string
}

const HISTORY_KEY = 'docflow_smart_search_history'
const STEP_LABELS = ['正在匹配公司…', '正在查询本地台账…', '正在整理答复…']

const query = ref('')
const loading = ref(false)
const stepIndex = ref(0)
let stepTimer: number | undefined

const quickTags = ref<QuickTag[]>([
  { label: '本月已收款', query: '本月已收款' },
  { label: '未结清合同', query: '未结清合同' },
  { label: '近期回单', query: '近期回单' },
  { label: '待审核单据', query: '待审核单据' },
])

const history = ref<string[]>(loadHistory())
const histCursor = ref(-1)

const result = ref<any>(null)
const showBasis = ref(false)
const copied = ref(false)
const activeTab = ref<'all' | 'contract' | 'settlement' | 'payment' | 'invoice' | 'other'>('all')

const previewOpen = ref(false)
const previewId = ref<number | null>(null)

// 往来单位与别名管理抽屉
const companyDrawer = ref(false)
const companies = ref<CompanyItem[]>([])
const companiesLoading = ref(false)
const newCompany = ref({ standard_name: '', aliases: '', role: '双边' })
const editingId = ref<number | null>(null)
const editForm = ref({ standard_name: '', aliases: '', role: '双边' })

function loadHistory(): string[] {
  try {
    const raw = localStorage.getItem(HISTORY_KEY)
    const parsed = raw ? JSON.parse(raw) : []
    return Array.isArray(parsed) ? parsed.slice(0, 10) : []
  } catch {
    return []
  }
}

function pushHistory(q: string) {
  const clean = q.trim()
  if (!clean) return
  const next = [clean, ...history.value.filter((x) => x !== clean)].slice(0, 10)
  history.value = next
  histCursor.value = -1
  try { localStorage.setItem(HISTORY_KEY, JSON.stringify(next)) } catch { /* 忽略 */ }
}

function startStepTicker() {
  stopStepTicker()
  stepIndex.value = 0
  stepTimer = window.setInterval(() => {
    if (stepIndex.value < STEP_LABELS.length - 1) stepIndex.value += 1
  }, 1100)
}

function stopStepTicker() {
  if (stepTimer !== undefined) {
    window.clearInterval(stepTimer)
    stepTimer = undefined
  }
}

async function runQuery(opts?: { selectedCompany?: string; includeAll?: boolean }) {
  const q = query.value.trim()
  if (!q || loading.value) return
  pushHistory(q)
  loading.value = true
  showBasis.value = false
  activeTab.value = 'all'
  startStepTicker()
  try {
    result.value = await http.post('/smart-search/query', {
      query: q,
      selected_company: opts?.selectedCompany || null,
      include_all_companies: !!opts?.includeAll,
    })
  } finally {
    stopStepTicker()
    loading.value = false
  }
}

function useQuickTag(tag: QuickTag) {
  query.value = tag.query
  runQuery()
}

function onInputKeydown(e: KeyboardEvent) {
  if (e.key === 'ArrowUp') {
    if (!history.value.length) return
    e.preventDefault()
    histCursor.value = Math.min(history.value.length - 1, histCursor.value + 1)
    query.value = history.value[histCursor.value]
  } else if (e.key === 'ArrowDown') {
    if (histCursor.value <= 0) {
      histCursor.value = -1
      query.value = ''
      return
    }
    e.preventDefault()
    histCursor.value -= 1
    query.value = history.value[histCursor.value]
  }
}

function escapeHtml(s: string): string {
  return s
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

const highlightedAnswer = computed(() => {
  const text = String(result.value?.answer || '')
  const safe = escapeHtml(text)
  return safe
    .replace(/([¥￥]?\d[\d,]*(?:\.\d{1,2})?\s*(?:元|万元|份|笔|张|个)?|\d{4}-\d{2}-\d{2})/g, '<strong class="ans-em">$1</strong>')
    .replace(/\n/g, '<br>')
})

async function copyAnswer() {
  const text = String(result.value?.answer || '').trim()
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    copied.value = true
    window.setTimeout(() => { copied.value = false }, 1500)
  } catch {
    ElMessage.warning('剪贴板写入失败，请手动复制')
  }
}

function docCategory(docType: string): 'contract' | 'settlement' | 'payment' | 'invoice' | 'other' {
  const t = docType || ''
  if (t.includes('合同') || t.includes('协议')) return 'contract'
  if (t.includes('结算') || t.includes('出货') || t.includes('入库') || t.includes('提货')) return 'settlement'
  if (t.includes('回单') || t.includes('收付') || t.includes('付款') || t.includes('收款')) return 'payment'
  if (t.includes('发票')) return 'invoice'
  return 'other'
}

const evidenceDocs = computed<EvidenceDoc[]>(() => result.value?.evidence_docs || [])

const tabCounts = computed(() => {
  const counts = { all: evidenceDocs.value.length, contract: 0, settlement: 0, payment: 0, invoice: 0, other: 0 }
  for (const d of evidenceDocs.value) {
    counts[docCategory(d.doc_type)] += 1
  }
  return counts
})

const filteredDocs = computed(() => {
  if (activeTab.value === 'all') return evidenceDocs.value
  return evidenceDocs.value.filter((d) => docCategory(d.doc_type) === activeTab.value)
})

const previewIds = computed(() => filteredDocs.value.map((d) => d.id))

const rawColumns = computed(() => {
  const rows = result.value?.raw_rows || []
  return rows.length ? Object.keys(rows[0]) : []
})

function fmtAmount(v: number): string {
  if (!v) return '—'
  return `¥${v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

function typeTagKind(docType: string): '' | 'success' | 'warning' | 'info' | 'danger' {
  const c = docCategory(docType)
  if (c === 'contract') return 'success'
  if (c === 'invoice') return 'warning'
  if (c === 'payment') return ''
  if (c === 'settlement') return 'info'
  return 'info'
}

function openPreview(doc: EvidenceDoc) {
  previewId.value = doc.id
  previewOpen.value = true
}

async function openOriginal(doc: EvidenceDoc) {
  if (desktop.available) {
    await desktop.openDocument(doc.id)
  } else {
    openPreview(doc)
  }
}

async function revealFolder(doc: EvidenceDoc) {
  if (desktop.available) {
    await desktop.revealDocument(doc.id)
  } else {
    ElMessage.info('请在桌面客户端中使用「所在文件夹」功能')
  }
}

async function loadCompanies() {
  companiesLoading.value = true
  try {
    const r: any = await http.get('/smart-search/companies')
    companies.value = r.items || []
  } finally {
    companiesLoading.value = false
  }
}

async function openCompanyDrawer() {
  companyDrawer.value = true
  await loadCompanies()
}

async function syncCompanies() {
  companiesLoading.value = true
  try {
    const r: any = await http.post('/smart-search/companies/sync')
    companies.value = r.items || []
    ElMessage.success(`同步完成，新增 ${r.added || 0} 家往来单位`)
  } finally {
    companiesLoading.value = false
  }
}

async function addCompany() {
  const name = newCompany.value.standard_name.trim()
  if (!name) return
  await http.post('/smart-search/companies', {
    standard_name: name,
    aliases: newCompany.value.aliases,
    role: newCompany.value.role,
  })
  newCompany.value = { standard_name: '', aliases: '', role: '双边' }
  ElMessage.success('已添加往来单位')
  await loadCompanies()
}

function startEdit(c: CompanyItem) {
  editingId.value = c.id
  editForm.value = { standard_name: c.standard_name, aliases: c.aliases_text, role: c.role }
}

async function saveEdit(id: number) {
  await http.put(`/smart-search/companies/${id}`, editForm.value)
  editingId.value = null
  ElMessage.success('已保存')
  await loadCompanies()
}

async function removeCompany(c: CompanyItem) {
  await ElMessageBox.confirm(`确认删除「${c.standard_name}」的别名映射？不会删除任何已归档文件。`, '删除确认', { type: 'warning' })
  await http.delete(`/smart-search/companies/${c.id}`)
  ElMessage.success('已删除')
  await loadCompanies()
}

onMounted(async () => {
  try {
    const r: any = await http.get('/smart-search/quick-tags')
    if (r?.items?.length) quickTags.value = r.items
  } catch { /* 使用内置默认标签 */ }
})

onBeforeUnmount(() => stopStepTicker())
</script>

<template>
  <div class="ss-wrap">
    <!-- 1. 顶部：搜索与消歧区 -->
    <section class="ss-card ss-top">
      <div class="ss-search-row">
        <el-input
          v-model="query"
          size="large"
          clearable
          placeholder="例如：和华润签了几个合同？回款了多少？或查找违约金条款"
          class="ss-input"
          @keydown="onInputKeydown"
          @keyup.enter="runQuery()"
        >
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-button type="primary" size="large" :loading="loading" @click="runQuery()">查询</el-button>
        <el-button size="large" :icon="OfficeBuilding" @click="openCompanyDrawer">往来单位别名</el-button>
      </div>

      <div v-if="!query.trim()" class="ss-tags">
        <span class="ss-tag-tip">快捷查询：</span>
        <el-tag
          v-for="tag in quickTags"
          :key="tag.query"
          class="ss-tag"
          effect="plain"
          round
          @click="useQuickTag(tag)"
        >{{ tag.label }}</el-tag>
        <span class="ss-hist-tip">支持 ↑ / ↓ 切换最近提问</span>
      </div>

      <!-- 多公司匹配消歧条 -->
      <div v-if="result?.status === 'disambiguation' && result?.candidates?.length" class="ss-disambig">
        <span class="ss-disambig-label">您要查的是：</span>
        <div class="ss-disambig-btns">
          <el-button
            v-for="c in result.candidates as Candidate[]"
            :key="c.id"
            size="small"
            type="primary"
            plain
            @click="runQuery({ selectedCompany: c.standard_name })"
          >{{ c.standard_name }}</el-button>
          <el-button size="small" @click="runQuery({ includeAll: true })">全部汇总</el-button>
        </div>
      </div>
    </section>

    <!-- 2. 中部：AI 答复卡片 -->
    <section v-if="loading || result" class="ss-card ss-answer-card">
      <div v-if="loading" class="ss-loading">
        <span class="ss-dot" />
        <span>{{ STEP_LABELS[stepIndex] }}</span>
      </div>

      <template v-else-if="result">
        <el-alert
          v-if="result.degraded"
          type="warning"
          :closable="false"
          show-icon
          class="ss-degraded"
          :title="`云端 AI 暂不可用，已切换为本地关键词检索${result.fallback_reason ? `（${result.fallback_reason}）` : ''}`"
        />

        <div class="ss-answer-head">
          <div class="ss-answer-meta">
            <span class="ss-answer-badge">{{ result.degraded ? '本地检索' : '查账结论' }}</span>
            <span v-if="result.matched_company" class="ss-company-chip">{{ result.matched_company }}</span>
            <span v-if="result.elapsed_ms" class="ss-elapsed">{{ (result.elapsed_ms / 1000).toFixed(2) }}s</span>
          </div>
          <el-button
            v-if="result.answer"
            size="small"
            :type="copied ? 'success' : 'default'"
            :icon="copied ? Check : CopyDocument"
            @click="copyAnswer"
          >{{ copied ? '✓ 已复制' : '复制答复' }}</el-button>
        </div>

        <div class="ss-answer-body" v-html="highlightedAnswer" />

        <div v-if="result.sql || rawColumns.length" class="ss-basis-bar">
          <el-button text size="small" type="info" @click="showBasis = !showBasis">
            {{ showBasis ? '收起查询依据' : '查看查询依据' }}
          </el-button>
        </div>

        <div v-if="showBasis" class="ss-basis-box">
          <div v-if="result.sql" class="ss-sql-block">
            <div class="ss-basis-title">执行 SQL</div>
            <pre class="ss-sql-pre">{{ result.sql }}</pre>
          </div>
          <div v-if="rawColumns.length" class="ss-raw-block">
            <div class="ss-basis-title">
              原始查库结果（{{ result.raw_rows.length }} 行{{ result.truncated ? '，已截断' : '' }}）
            </div>
            <el-table :data="result.raw_rows" size="small" border max-height="220">
              <el-table-column v-for="col in rawColumns" :key="col" :prop="col" :label="col" min-width="110" show-overflow-tooltip />
            </el-table>
          </div>
        </div>
      </template>
    </section>

    <!-- 3. 底部：原件溯源列表 -->
    <section class="ss-card ss-evidence">
      <div class="ss-ev-head">
        <div class="ss-ev-tabs">
          <button type="button" class="ss-tab" :class="{ on: activeTab === 'all' }" @click="activeTab = 'all'">
            全部 ({{ tabCounts.all }})
          </button>
          <button type="button" class="ss-tab" :class="{ on: activeTab === 'contract' }" @click="activeTab = 'contract'">
            合同 ({{ tabCounts.contract }})
          </button>
          <button type="button" class="ss-tab" :class="{ on: activeTab === 'settlement' }" @click="activeTab = 'settlement'">
            结算 ({{ tabCounts.settlement }})
          </button>
          <button type="button" class="ss-tab" :class="{ on: activeTab === 'payment' }" @click="activeTab = 'payment'">
            回单 ({{ tabCounts.payment }})
          </button>
          <button type="button" class="ss-tab" :class="{ on: activeTab === 'invoice' }" @click="activeTab = 'invoice'">
            发票 ({{ tabCounts.invoice }})
          </button>
          <button v-if="tabCounts.other" type="button" class="ss-tab" :class="{ on: activeTab === 'other' }" @click="activeTab = 'other'">
            其他 ({{ tabCounts.other }})
          </button>
        </div>
      </div>

      <div v-if="!result" class="ss-empty">
        <el-icon :size="36" color="var(--df-muted)"><Document /></el-icon>
        <p>输入业务问题开始查账，或点击上方快捷标签</p>
      </div>
      <div v-else-if="!filteredDocs.length" class="ss-empty">
        <p>当前筛选下暂无关联原件</p>
      </div>
      <div v-else class="ss-ev-list">
        <div v-for="doc in filteredDocs" :key="doc.id" class="ss-ev-row">
          <div class="ss-ev-main">
            <el-tag size="small" :type="typeTagKind(doc.doc_type)" effect="light" class="ss-ev-type">
              {{ doc.doc_type || '其他' }}
            </el-tag>
            <el-tooltip :content="doc.file_name" placement="top" :show-after="400">
              <span class="ss-ev-name" @click="openPreview(doc)">{{ doc.file_name }}</span>
            </el-tooltip>
            <span v-if="doc.contract_no" class="ss-ev-cno">{{ doc.contract_no }}</span>
            <span class="ss-ev-date">{{ doc.biz_date || '—' }}</span>
            <span class="ss-ev-amt">{{ fmtAmount(doc.amount) }}</span>
          </div>
          <div class="ss-ev-actions">
            <el-button size="small" text :icon="View" @click="openPreview(doc)">预览</el-button>
            <el-button v-if="desktop.available" size="small" text type="primary" :disabled="!doc.file_exists" @click="openOriginal(doc)">
              打开原件
            </el-button>
            <el-button v-if="desktop.available" size="small" text :icon="FolderOpened" :disabled="!doc.file_exists" @click="revealFolder(doc)">
              所在文件夹
            </el-button>
          </div>
          <div v-if="doc.snippet" class="ss-ev-snip">命中片段：{{ doc.snippet }}</div>
        </div>
      </div>
    </section>

    <PreviewDialog v-model="previewOpen" v-model:doc-id="previewId" :ids="previewIds" title="原件预览" />

    <!-- 往来单位与别名管理抽屉 -->
    <el-drawer v-model="companyDrawer" title="往来单位与简称映射" size="640px">
      <div class="ss-drawer-top">
        <el-button :icon="Refresh" :loading="companiesLoading" @click="syncCompanies">从已归档文档/台账自动发现</el-button>
      </div>
      <div class="ss-add-company">
        <el-input v-model="newCompany.standard_name" placeholder="公司标准全称" />
        <el-input v-model="newCompany.aliases" placeholder="简称（逗号分隔，如：华润,华润贸易）" />
        <el-select v-model="newCompany.role" style="width: 130px">
          <el-option label="双边" value="双边" />
          <el-option label="下游客户" value="下游客户" />
          <el-option label="上游供应商" value="上游供应商" />
        </el-select>
        <el-button type="primary" @click="addCompany">添加</el-button>
      </div>

      <el-table v-loading="companiesLoading" :data="companies" size="small" border style="margin-top: 12px">
        <el-table-column label="标准全称" min-width="180">
          <template #default="{ row }">
            <el-input v-if="editingId === row.id" v-model="editForm.standard_name" size="small" />
            <span v-else>{{ row.standard_name }}</span>
          </template>
        </el-table-column>
        <el-table-column label="简称/别名" min-width="160">
          <template #default="{ row }">
            <el-input v-if="editingId === row.id" v-model="editForm.aliases" size="small" placeholder="逗号分隔" />
            <span v-else class="muted">{{ row.aliases_text || '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="角色" width="110">
          <template #default="{ row }">
            <el-select v-if="editingId === row.id" v-model="editForm.role" size="small">
              <el-option label="双边" value="双边" />
              <el-option label="下游客户" value="下游客户" />
              <el-option label="上游供应商" value="上游供应商" />
            </el-select>
            <span v-else>{{ row.role }}</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="120" fixed="right">
          <template #default="{ row }">
            <template v-if="editingId === row.id">
              <el-button size="small" type="primary" text @click="saveEdit(row.id)">保存</el-button>
              <el-button size="small" text @click="editingId = null">取消</el-button>
            </template>
            <template v-else>
              <el-button size="small" text type="primary" @click="startEdit(row)">编辑</el-button>
              <el-button size="small" text type="danger" @click="removeCompany(row)">删除</el-button>
            </template>
          </template>
        </el-table-column>
      </el-table>
    </el-drawer>
  </div>
</template>

<style scoped>
.ss-wrap { display: flex; flex-direction: column; gap: 14px; height: 100%; min-height: 0; }
.ss-card { background: var(--df-surface); border: 1px solid var(--df-line); border-radius: var(--df-radius-sm); padding: 16px 18px; box-shadow: var(--df-shadow-sm); }
.ss-search-row { display: flex; gap: 10px; align-items: center; }
.ss-input { flex: 1; }
.ss-tags { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.ss-tag-tip { font-size: 12px; color: var(--df-muted); }
.ss-tag { cursor: pointer; }
.ss-hist-tip { margin-left: auto; font-size: 12px; color: var(--df-muted); }

.ss-disambig { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin-top: 12px; padding: 10px 12px; background: var(--df-tint); border-radius: 10px; }
.ss-disambig-label { font-weight: 600; color: var(--df-green-deep); font-size: 13px; }
.ss-disambig-btns { display: flex; flex-wrap: wrap; gap: 8px; }

.ss-answer-card { background: linear-gradient(180deg, var(--df-tint) 0%, var(--df-surface) 100%); }
.ss-loading { display: flex; align-items: center; gap: 10px; color: var(--df-green-deep); font-weight: 600; padding: 6px 0; }
.ss-dot { width: 10px; height: 10px; border-radius: 50%; background: var(--df-green); animation: ss-pulse 1s infinite alternate; }
@keyframes ss-pulse { from { opacity: .4; transform: scale(.85); } to { opacity: 1; transform: scale(1.1); } }

.ss-degraded { margin-bottom: 12px; }
.ss-answer-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; gap: 8px; }
.ss-answer-meta { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ss-answer-badge { font-size: 12px; font-weight: 700; color: var(--df-green-deep); background: var(--df-tint-2); padding: 2px 10px; border-radius: 999px; }
.ss-company-chip { font-size: 12px; color: var(--df-ink-2); background: var(--df-surface-2); border: 1px solid var(--df-line); padding: 2px 10px; border-radius: 999px; }
.ss-elapsed { font-size: 12px; color: var(--df-muted); }

.ss-answer-body { font-size: 15px; line-height: 1.75; color: var(--df-ink); }
.ss-answer-body :deep(.ans-em) { color: var(--df-green-deep); font-weight: 700; }

.ss-basis-bar { display: flex; justify-content: flex-end; margin-top: 6px; }
.ss-basis-box { margin-top: 8px; padding-top: 10px; border-top: 1px dashed var(--df-line); display: flex; flex-direction: column; gap: 10px; }
.ss-basis-title { font-size: 12px; font-weight: 600; color: var(--df-muted); margin-bottom: 4px; }
.ss-sql-pre { margin: 0; padding: 10px 12px; border-radius: 8px; background: var(--df-surface-2); font-family: ui-monospace, Consolas, monospace; font-size: 12px; white-space: pre-wrap; word-break: break-all; color: var(--df-ink-2); }

.ss-evidence { flex: 1; min-height: 220px; display: flex; flex-direction: column; overflow: hidden; }
.ss-ev-head { display: flex; align-items: center; justify-content: space-between; padding-bottom: 10px; border-bottom: 1px solid var(--df-line); }
.ss-ev-tabs { display: flex; gap: 6px; flex-wrap: wrap; }
.ss-tab { border: 1px solid transparent; background: transparent; color: var(--df-ink-2); padding: 4px 12px; border-radius: 999px; font-size: 12.5px; cursor: pointer; transition: .15s; }
.ss-tab:hover { background: var(--df-surface-2); }
.ss-tab.on { background: var(--df-tint); color: var(--df-green-deep); font-weight: 600; border-color: var(--df-tint-2); }

.ss-empty { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; color: var(--df-muted); gap: 8px; padding: 32px 0; }
.ss-ev-list { flex: 1; overflow-y: auto; display: flex; flex-direction: column; }
.ss-ev-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 10px 4px; border-bottom: 1px solid var(--df-line); }
.ss-ev-main { display: flex; align-items: center; gap: 10px; flex: 1; min-width: 0; }
.ss-ev-type { flex: 0 0 auto; }
.ss-ev-name { flex: 1; min-width: 140px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; cursor: pointer; }
.ss-ev-name:hover { color: var(--df-green-deep); text-decoration: underline; }
.ss-ev-cno { font-size: 12px; color: var(--df-muted); font-family: ui-monospace, Consolas, monospace; flex: 0 0 auto; }
.ss-ev-date { font-size: 12.5px; color: var(--df-ink-2); width: 92px; text-align: right; flex: 0 0 auto; }
.ss-ev-amt { font-size: 13px; font-weight: 600; color: var(--df-ink); width: 120px; text-align: right; font-variant-numeric: tabular-nums; flex: 0 0 auto; }
.ss-ev-actions { display: flex; align-items: center; gap: 2px; flex: 0 0 auto; }
.ss-ev-snip { width: 100%; font-size: 12px; color: var(--df-ink-2); background: var(--df-surface-2); padding: 6px 10px; border-radius: 6px; }

.ss-drawer-top { display: flex; justify-content: space-between; margin-bottom: 12px; }
.ss-add-company { display: grid; grid-template-columns: 1.2fr 1.2fr auto auto; gap: 8px; align-items: center; }
</style>
