<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onActivated, onBeforeUnmount, onDeactivated, ref } from 'vue'
import { useRouter } from 'vue-router'
import { UploadFilled } from '@element-plus/icons-vue'
import http from '../api/client'
import DocThumb from '../components/DocThumb.vue'
import PreviewDialog from '../components/PreviewDialog.vue'

const router = useRouter()
const uploading = ref(false)
const progress = ref(0)
const dragging = ref(false)
const dirSource = ref('')
const recursive = ref(true)
const job = ref<any>(null)
const results = ref<any[]>([])
const inbox = ref<any>({})
const components = ref<any>({})
const previewOpen = ref(false)
const previewId = ref<number | null>(null)
let timer: number | undefined
let compTimer: number | undefined

const STATUS: Record<string, [string, string]> = {
  pending: ['待整理', 'info'], processing: ['识别中', 'primary'], archived: ['已归档', 'success'],
  need_review: ['待审核', 'warning'], failed: ['失败', 'danger'], duplicate: ['重复', 'info'],
  recycled: ['回收站', 'info'],
}
const ids = computed(() => results.value.map((r) => r.id))
const percent = computed(() => (job.value?.total ? Math.round((job.value.processed / job.value.total) * 100) : 0))

async function refreshInbox() { inbox.value = await http.get('/processing/inbox/check') }

let pollSeq = 0
const resultJobId = ref<number | null>(null)
const resultPage = ref(1)
const resultTotal = ref(0)
const pageSize = 200

const dryOpen = ref(false)
const dryLoading = ref(false)
const dryConfirming = ref(false)
const dryData = ref<any>(null)
const dryRows = ref<any[]>([])
const drySkipped = ref<any[]>([])
const cats = ref<any[]>([])
const docTypes = ref<string[]>([])
const undoBusy = ref(false)

const dryCheckedCount = computed(() => dryRows.value.filter((r) => r.selected).length)

async function ensureCatalogs() {
  if (!cats.value.length) cats.value = await http.get('/categories/flat')
  if (!docTypes.value.length) docTypes.value = await http.get('/documents/types')
}

async function runDryRun() {
  dryLoading.value = true
  drySkipped.value = []
  try {
    await ensureCatalogs()
    const r: any = await http.post('/processing/dry-run', {
      source_dir: dirSource.value || null,
      recursive: recursive.value,
    })
    dryData.value = r
    dryRows.value = (r.items || []).map((x: any) => ({ ...x, _orig_cat_id: x.category_id }))
    dryOpen.value = true
  } catch { /* 拦截器已提示 */ } finally {
    dryLoading.value = false
  }
}

function dryTargetPreview(row: any): string {
  if (row.action === 'duplicate') return '仅记重复，不移动'
  if (row.action === 'need_review') return '进入待审核队列（暂不移动）'
  return row._targetError || (row._targetLoading ? '正在计算目标路径…' : row.target_path)
}

function dryItem(row: any) {
  return {
    source_path: row.source_path, source_sha256: row.source_sha256, source_size: row.source_size,
    action: row.action, document_type: row.document_type || '', category_id: row.category_id ?? null,
    filename: row.suggested_name || '', duplicate_reason: row.duplicate_of?.label || '',
    target_path: row.target_path || '', transfer_mode: row.transfer_mode || '',
  }
}

async function refreshDryTarget(row: any) {
  const revision = (row._revision || 0) + 1
  row._revision = revision
  row._targetLoading = true
  row._targetError = ''
  try {
    const result: any = await http.post('/processing/dry-run/target', dryItem(row))
    if (row._revision === revision) Object.assign(row, result)
  } catch {
    if (row._revision === revision) row._targetError = '计算失败，请重新预演'
  } finally {
    if (row._revision === revision) row._targetLoading = false
  }
}

async function confirmDryRun() {
  const picked = dryRows.value.filter((r) => r.selected)
  if (!picked.length) {
    ElMessage.warning('请先勾选要执行的文件')
    return
  }
  if (picked.some((r) => r.action === 'archive' && (r._targetLoading || r._targetError))) {
    ElMessage.warning('请等待目标路径计算完成，或重新预演失败项')
    return
  }
  dryConfirming.value = true
  try {
    const payload = {
      source_dir: dryData.value?.source_dir || dirSource.value || null,
      items: picked.map(dryItem),
    }
    const res: any = await http.post('/processing/dry-run/confirm', payload)
    dryOpen.value = false
    drySkipped.value = res.skipped_changed || []
    if (res.skipped_changed?.length) {
      ElMessage.warning(`已执行 ${res.executed?.length || 0} 项，${res.skipped_changed.length} 项因源文件或目标变化已退出本批`)
    } else {
      ElMessage.success(`预演批次 #${res.job_id} 已执行 ${res.executed?.length || 0} 项`)
    }
    ++pollSeq
    resultJobId.value = res.job_id
    job.value = { id: res.job_id }
    await refreshInbox()
    await pollJob()
  } finally {
    dryConfirming.value = false
  }
}

async function undoBatch() {
  if (!resultJobId.value) return
  await ElMessageBox.confirm(`按批次撤销任务 #${resultJobId.value} 中全部可撤销的归档文件？`, '按批次撤销', { type: 'warning' })
  undoBusy.value = true
  try {
    const r: any = await http.post(`/processing/jobs/${resultJobId.value}/undo`)
    const n = r.undone?.length || 0
    const s = r.skipped?.length || 0
    if (s) ElMessage.warning(`已撤销 ${n} 项，另有 ${s} 项跳过`)
    else ElMessage.success(`已撤销本批 ${n} 项`)
    await refreshInbox()
    results.value = []
    await pollJob()
  } finally {
    undoBusy.value = false
  }
}

async function pollJob() {
  const seq = ++pollSeq
  const tracked = job.value?.id
  const task = tracked ? await http.get(`/processing/jobs/${tracked}`)
    : await http.get('/processing/jobs/current') || (await http.get('/processing/jobs', { params: { limit: 1 } }))[0]
  if (seq !== pollSeq || !task) return
  const running = ['running', 'queued', 'paused'].includes(task.status)
  const changed = task.id !== resultJobId.value
  if (!changed && !running && !tracked && results.value.length) return
  if (changed) {
    resultPage.value = 1
    results.value = []
  }
  const page = resultPage.value
  const rows = await http.get(`/processing/jobs/${task.id}/documents`, {
    params: { limit: pageSize, offset: (page - 1) * pageSize },
  })
  if (seq !== pollSeq) return
  results.value = rows
  resultJobId.value = task.id
  resultTotal.value = task.processed
  job.value = running ? task : null
  if (tracked && !running) {
    if (task.status !== 'completed') ElMessage.info('任务已取消或中断')
    else if (task.failed) ElMessage.warning(`整理结束，${task.failed} 个文件处理失败`)
    else ElMessage.success('整理任务已完成')
  }
}

function showPage() {
  results.value = []
  pollJob()
}

async function start() {
  try {
    const r: any = await http.post('/processing/jobs', { source_dir: dirSource.value || null, recursive: recursive.value })
    ElMessage.success(`任务 #${r.id} 已启动（${r.total} 个文件）`)
    ++pollSeq
    job.value = r
    await refreshInbox()
    await pollJob()
  } catch { /* 拦截器已提示 */ }
}

async function cancel() {
  if (!job.value) return
  await http.post(`/processing/jobs/${job.value.id}/cancel`)
  await pollJob()
}

async function pauseOrResume() {
  if (!job.value) return
  const action = job.value.status === 'paused' ? 'resume' : 'pause'
  await http.post(`/processing/jobs/${job.value.id}/${action}`)
  await pollJob()
}

async function retryFailed() {
  const r: any = await http.post('/processing/retry-failed')
  ElMessage.success(`重试任务 #${r.id} 启动`)
  ++pollSeq
  job.value = r
  await pollJob()
}

async function onDrop(ev: DragEvent) {
  dragging.value = false
  ev.preventDefault()
  const files = (ev as any).dataTransfer?.files
  if (files?.length) await doUpload(Array.from(files))
}

async function pickFiles(e: Event) {
  const files = (e.target as HTMLInputElement).files
  if (files?.length) await doUpload(Array.from(files))
}

async function doUpload(list: File[]) {
  uploading.value = true
  progress.value = 0
  const fd = new FormData()
  list.forEach((f) => fd.append('files', f))
  try {
    const r: any = await http.post('/documents/upload', fd, {
      onUploadProgress: (e) => { progress.value = Math.round((e.loaded / (e.total || 1)) * 100) },
    })
    if (r.rejected?.length) ElMessage.warning(`${r.saved.length} 个入库；${r.rejected.length} 个被拒（类型不支持或超限）`)
    else ElMessage.success(`${r.saved.length} 个文件已入库并开始识别`)
    ++pollSeq
    if (r.job) job.value = r.job
    await refreshInbox()
    await pollJob()
  } finally {
    uploading.value = false
  }
}

async function refreshComponents() { components.value = await http.get('/system/components') }

function openPreview(row: any) {
  previewId.value = row.id
  previewOpen.value = true
}

async function toReview() {
  const n = job.value?.need_review ?? results.value.filter((r) => r.status === 'need_review').length
  if (!n) { ElMessage.info('本次没有待审核文档'); return }
  await router.push('/review')
}

onActivated(() => {
  refreshInbox(); pollJob(); refreshComponents()
  timer = window.setInterval(() => { pollJob(); refreshInbox() }, 2500)
  compTimer = window.setInterval(refreshComponents, 15000)
})
function stopPolling() {
  ++pollSeq
  window.clearInterval(timer)
  window.clearInterval(compTimer)
}
onDeactivated(stopPolling)
onBeforeUnmount(stopPolling)
</script>

<template>
  <div class="org">
    <div class="split org-grid">
      <el-card class="page-card" header="拖入文件即整理">
        <div class="drop" :class="{ over: dragging }" @dragover.prevent="dragging = true"
             @dragleave.prevent="dragging = false" @drop="onDrop">
          <div class="drop-chip"><el-icon :size="25"><UploadFilled /></el-icon></div>
          <div class="drop-title">把文件拖到这里</div>
          <div class="drop-sub">支持多选，PDF、Word、Excel、图片都能识</div>
          <label class="link"><input type="file" multiple hidden @change="pickFiles" />也可以点击选择文件</label>
          <el-progress v-if="uploading" :percentage="progress" style="width: 70%; margin: 10px auto 0" />
        </div>
        <div class="inbox-line muted">
          待整理区：{{ inbox.count ?? 0 }} 个文件 · {{ ((inbox.bytes || 0) / 1048576).toFixed(1) }} MB
        </div>
      </el-card>

      <div>
        <el-card class="page-card" header="按目录整理">
          <el-input v-model="dirSource" placeholder="留空 = 待整理区；也可填绝对路径，如 D:\待整理" clearable />
          <div class="row" style="margin: 10px 0">
            <el-switch v-model="recursive" active-text="递归子目录" />
            <el-button :disabled="!!job" :loading="dryLoading" @click="runDryRun">预演试运行</el-button>
            <el-button type="primary" :disabled="!!job" @click="start">开始整理</el-button>
            <el-button @click="refreshInbox">刷新状态</el-button>
            <el-button size="small" @click="retryFailed">重试失败</el-button>
          </div>
          <el-alert v-if="job" :closable="false" type="primary">
            <div class="row-between">
              <span>任务 #{{ job.id }}（{{ job.kind }}）· {{ job.status }}</span>
              <div class="row">
                <el-button size="small" text @click="pauseOrResume">{{ job.status === 'paused' ? '继续' : '暂停' }}</el-button>
                <el-button size="small" text @click="cancel">取消</el-button>
              </div>
            </div>
            <el-progress :percentage="percent" :indeterminate="job.status === 'running' && !job.total" />
            <div class="row job-stat">
              <el-tag size="small" type="success">归档 {{ job.archived }}</el-tag>
              <el-tag size="small" type="warning">待审 {{ job.need_review }}</el-tag>
              <el-tag size="small" type="info">重复 {{ job.duplicate }}</el-tag>
              <el-tag size="small" type="danger">失败 {{ job.failed }}</el-tag>
              <div class="grow" />
              <el-button link type="primary" size="small" @click="toReview">去审核 →</el-button>
            </div>
          </el-alert>
          <div v-else class="muted hint">
            任务空闲。监控目录/邮箱收件会在后台自动整理，这里也可以手动指定一个目录。
          </div>
          <div class="hint" :class="{ warn: components.keep_original_files === false }" style="margin-top: 8px; font-size: 12px">
            <template v-if="components.keep_original_files === false">
              注意：当前已关闭「保留原文件」，整理外部目录会直接移动原位置文件（可在 设置→目录与归档 改回复制）。
            </template>
            <template v-else>
              安全模式：整理外部目录/监控目录时默认只复制不移动，原位置文件保持不变（可在 设置→目录与归档 调整）。
            </template>
          </div>
        </el-card>

        <el-card class="page-card" header="后台组件">
          <div class="comp-grid">
            <span>目录监控<el-tag size="small" :type="components.watcher?.running ? 'success' : 'info'">{{ components.watcher?.running ? `${components.watcher?.dirs?.length || 0} 个目录` : '未启用' }}</el-tag></span>
            <span>邮箱接收<el-tag size="small" :type="components.email?.running ? 'success' : 'info'">{{ components.email?.last_new ?? 0 }} 新附件</el-tag></span>
            <span>对账巡检<el-tag size="small" :type="components.recon?.running ? 'success' : 'info'">{{ components.recon?.running ? '运行中' : '关闭' }}</el-tag></span>
            <span>识别线程<el-tag size="small" :type="components.pipeline_running ? 'warning' : 'info'">{{ components.pipeline_running ? '忙碌' : '空闲' }}</el-tag></span>
          </div>
        </el-card>
      </div>
    </div>

    <el-alert v-if="drySkipped.length" type="warning" style="margin-bottom: 12px"
              :title="`以下 ${drySkipped.length} 个项目在确认时检测到源文件或目标路径变化，已退出本批，请复核后重试：`"
              @close="drySkipped = []">
      <div v-for="(s, idx) in drySkipped" :key="idx" class="mono hint">
        {{ s.source_path }} — {{ s.reason }}
      </div>
    </el-alert>

    <el-card v-if="results.length || resultPage > 1" class="page-card">
      <template #header>
        <div class="row-between">
          <span>任务 #{{ resultJobId }} 整理结果（点击预览原件）</span>
          <el-button size="small" :loading="undoBusy" @click="undoBatch">撤销本批</el-button>
        </div>
      </template>
      <el-pagination v-if="resultTotal > pageSize" v-model:current-page="resultPage" :page-size="pageSize"
        :total="resultTotal" layout="prev, pager, next" @current-change="showPage" />
      <div class="res-grid">
        <div v-for="r in results" :key="r.id" class="res" @click="openPreview(r)">
          <DocThumb :doc-id="r.id" :file-type="r.file_type" :size="64" :exists="r.file_exists !== false"
                  class="res-thumb" />
          <div class="res-main">
            <div class="res-name">{{ r.current_filename }}</div>
            <div class="res-meta">
              <el-tag size="small" :type="STATUS[r.status]?.[1] as any">{{ STATUS[r.status]?.[0] || r.status }}</el-tag>
              <span class="muted">{{ r.document_type || '—' }}</span>
              <span class="mono muted">{{ r.confidence != null ? Math.round(r.confidence * 100) + '%' : '' }}</span>
            </div>
            <div v-if="r.error" class="err">{{ r.error }}</div>
            <div v-for="(w, i) in r.parse_warnings || []" :key="i" class="warn-line">⚠ {{ w }}</div>
          </div>
        </div>
      </div>
    </el-card>

    <PreviewDialog v-model="previewOpen" v-model:doc-id="previewId" :ids="ids"
                   :title="results.find((r) => r.id === previewId)?.current_filename || ''" />

    <el-dialog v-model="dryOpen" title="整理前预演（试运行，未修改任何文件或记录）" width="92%" style="max-width: 1220px">
      <div v-if="dryData" class="row" style="margin-bottom: 10px">
        <el-tag>扫描待处理 {{ dryData.summary.total }} 项</el-tag>
        <el-tag type="success">预计归档 {{ dryData.summary.archive }}</el-tag>
        <el-tag type="warning">建议送审 {{ dryData.summary.need_review }}</el-tag>
        <el-tag type="info">内容重复 {{ dryData.summary.duplicate }}</el-tag>
        <el-tag v-if="dryData.summary.conflicts" type="danger">重名冲突 {{ dryData.summary.conflicts }}</el-tag>
        <el-tag v-if="dryData.summary.external" type="info">外部目录只复制 {{ dryData.summary.external }}</el-tag>
        <span v-if="dryData.summary.skipped_known" class="muted hint">另有 {{ dryData.summary.skipped_known }} 份已处理且未变化的文件已跳过</span>
      </div>
      <el-table :data="dryRows" size="small" max-height="460" border>
        <el-table-column label="选" width="44" align="center">
          <template #default="{ row }"><el-checkbox v-model="row.selected" /></template>
        </el-table-column>
        <el-table-column label="原文件" min-width="190">
          <template #default="{ row }">
            <div style="font-weight: 600">{{ row.original_filename }}</div>
            <div class="mono muted" style="font-size: 11px; word-break: break-all">{{ row.source_path }}</div>
            <el-tag size="small" :type="row.transfer_mode === 'copy' ? 'info' : 'warning'" style="margin-top: 2px">
              {{ row.transfer_mode === 'copy' ? '复制（保留原件）' : '移动' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="动作" width="108">
          <template #default="{ row }">
            <el-select v-model="row.action" size="small" @change="refreshDryTarget(row)">
              <el-option label="归档" value="archive" />
              <el-option label="送审" value="need_review" />
              <el-option label="记重复" value="duplicate" />
            </el-select>
          </template>
        </el-table-column>
        <el-table-column label="类型 / 分类" min-width="170">
          <template #default="{ row }">
            <el-input v-model="row.document_type" size="small" placeholder="单据类型" style="margin-bottom: 4px" @change="refreshDryTarget(row)" />
            <el-select v-model="row.category_id" size="small" clearable placeholder="归档分类" style="width: 100%" @change="refreshDryTarget(row)">
              <el-option v-for="c in cats" :key="c.id" :label="c.path || c.name" :value="c.id" />
            </el-select>
          </template>
        </el-table-column>
        <el-table-column label="建议文件名与目标路径" min-width="250">
          <template #default="{ row }">
            <el-input v-model="row.suggested_name" size="small" :disabled="row.action !== 'archive'" @change="refreshDryTarget(row)" />
            <div class="mono muted" style="font-size: 11px; margin-top: 3px; word-break: break-all">
              {{ dryTargetPreview(row) }}
            </div>
            <el-tag v-if="row.conflict !== 'none'" size="small" type="warning" style="margin-top: 2px">
              {{ row.conflict_detail || '重名顺延' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="关键证据 / 待审核原因" min-width="220">
          <template #default="{ row }">
            <div v-for="(r, i) in row.review_reasons || []" :key="i" style="color: var(--el-color-warning); font-size: 12px">
              • {{ r }}
            </div>
            <el-popover v-if="row.evidence?.fields?.length || row.evidence?.rule_hits?.length" placement="left" :width="360" trigger="click">
              <template #reference>
                <el-button size="small" link type="primary">查看证据（{{ row.evidence?.fields?.length || 0 }} 字段）</el-button>
              </template>
              <div v-for="f in row.evidence?.fields || []" :key="f.name" style="font-size: 12px; margin-bottom: 4px">
                <b>{{ f.name }}</b>：{{ f.value }} <span class="muted">({{ Math.round(f.confidence * 100) }}%{{ f.page ? ` · P${f.page}` : '' }})</span>
                <div v-if="f.snippet" class="muted">{{ f.snippet }}</div>
              </div>
              <div v-for="h in row.evidence?.rule_hits || []" :key="h.rule_id" class="muted" style="font-size: 11px">
                命中规则：{{ h.name }}（{{ h.where }}）
              </div>
            </el-popover>
          </template>
        </el-table-column>
      </el-table>
      <template #footer>
        <el-button @click="dryOpen = false">取消预演</el-button>
        <el-button type="primary" :loading="dryConfirming" :disabled="!dryCheckedCount" @click="confirmDryRun">
          确认执行已选（{{ dryCheckedCount }} 项）
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.org-grid { grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr); }
.drop { border: 1.5px dashed var(--df-line); border-radius: 18px; padding: 28px 18px; text-align: center;
  color: var(--el-text-color-secondary); background: var(--df-surface-2); transition: .18s; cursor: pointer; }
.drop.over, .drop:hover { border-color: var(--df-green); background: var(--df-tint); }
.drop-chip { width: 56px; height: 56px; margin: 0 auto 10px; border-radius: 50%; display: grid; place-items: center;
  background: var(--df-surface); color: var(--df-green); box-shadow: var(--df-shadow-sm); }
.drop.over .drop-chip, .drop:hover .drop-chip { background: var(--df-green); color: #fff; }
.drop-title { font-size: 14.5px; font-weight: 650; color: var(--df-ink); }
.drop-sub { font-size: 12.5px; margin-top: 3px; }
.link { color: var(--el-color-primary); cursor: pointer; display: inline-block; margin-top: 6px; font-size: 13px; }
.inbox-line { margin-top: 8px; font-size: 12.5px; }
.row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.row-between { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.job-stat { margin-top: 8px; }
.comp-grid { display: flex; gap: 16px; flex-wrap: wrap; font-size: 13px; }
.comp-grid span { display: flex; align-items: center; gap: 6px; }
.res-grid { display: grid; gap: 10px; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); }
.res { display: flex; gap: 10px; align-items: center; padding: 10px; border-radius: 16px; cursor: pointer;
  background: var(--df-surface); box-shadow: var(--df-shadow-sm); transition: box-shadow .15s, transform .15s; }
.res:hover { box-shadow: var(--df-shadow); transform: translateY(-2px); }
.res-thumb { flex: 0 0 64px; }
.res-main { min-width: 0; }
.res-name { font-size: 13px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.res-meta { display: flex; gap: 6px; align-items: center; font-size: 12px; margin-top: 3px; flex-wrap: wrap; }
.err { color: var(--el-color-danger); font-size: 12px; margin-top: 2px; }
.warn-line { color: var(--el-color-warning); font-size: 11.5px; margin-top: 2px; }
.warn { color: var(--el-color-warning); }
@media (max-width: 1080px) { .org-grid { grid-template-columns: minmax(0, 1fr); } }
</style>
