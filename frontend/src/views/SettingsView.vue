<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onActivated, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import http, { desktop } from '../api/client'
import SelfCheckPanel from '../components/SelfCheckPanel.vue'
import LocalDiagnosticsPanel from '../components/LocalDiagnosticsPanel.vue'
import TemplateField from '../components/TemplateField.vue'
import { useUpdateCheck } from '../composables/useUpdateCheck'
import { ARCHIVE_PRESETS, ARCHIVE_TOKENS, RENAME_PRESETS, RENAME_TOKENS } from '../utils/templates'
import { fmtTime } from '../utils/format'

const router = useRouter()

const s = ref<any>(null)
// 归档预设以后端返回为准（/api/settings → archive_template_presets），拿不到时回退前端内置
const archivePresets = computed(() => {
  const list = s.value?.archive_template_presets
  return Array.isArray(list) && list.length ? list : ARCHIVE_PRESETS
})
const tab = ref('dirs')
const saving = ref(false)
const aiTesting = ref(false)
const emailConnTesting = ref(false)
const emailTesting = ref(false)
const newPwd = ref('')
const watchDirsText = ref('')
const backups = ref<any[]>([])
const inventory = ref<any>(null)
const backupBusy = ref(false)
const components = ref<any>(null)
const info = ref<any>(null)
const {
  updateInfo,
  checking: checkingUpdate,
  loadStatus: loadUpdateStatus,
  checkForUpdates,
  openDownload,
} = useUpdateCheck()

async function load() {
  s.value = await http.get('/settings')
  if (!s.value.update) s.value.update = { enabled: true, custom_url: '' }
  // 后端存的是小数容差，界面上按百分比更好读，也更好改
  s.value.bundle.amount_tolerance_pct = Math.round(Number(s.value.bundle.amount_tolerance || 0) * 1000) / 10
  s.value.recon_payment_pct = Math.round(Number(s.value.recon_payment_tolerance_pct || 0) * 1000) / 10
  watchDirsText.value = (s.value.watch.dirs || []).join('\n')
  backups.value = await http.get('/backup/list')
  inventory.value = await http.get('/backup/inventory')
  components.value = await http.get('/system/components')
  info.value = await http.get('/system/info')
  await loadUpdateStatus()
}

async function save() {
  saving.value = true
  try {
    const payload: any = {
      document_root: s.value.document_root, inbox_root: s.value.inbox_root,
      archive_template: s.value.archive_template, rename_template: s.value.rename_template,
      auto_archive_threshold: s.value.auto_archive_threshold,
      review_threshold: s.value.review_threshold,
      w_rule: s.value.weights.rule, w_field: s.value.weights.field,
      w_keyword: s.value.weights.keyword, w_ai: s.value.weights.ai,
      allow_overwrite: s.value.allow_overwrite,
      keep_original_files: s.value.keep_original_files,
      recycle_retention_days: s.value.recycle_retention_days,
      queue_worker_processes: s.value.queue_worker_processes, max_upload_mb: s.value.max_upload_mb,
      ocr_enabled: s.value.ocr_enabled, ocr_max_pages: s.value.ocr_max_pages,
      ai_enabled: s.value.ai.enabled, ai_base_url: s.value.ai.base_url,
      ai_model: s.value.ai.model, ai_timeout: s.value.ai.timeout, ai_disable_thinking: s.value.ai.disable_thinking,
      watch_enabled: s.value.watch.enabled, watch_interval: s.value.watch.interval,
      seal_detect_enabled: s.value.seal_detect_enabled,
      email_enabled: s.value.email.enabled, email_imap_host: s.value.email.host,
      email_imap_port: s.value.email.port, email_ssl: s.value.email.ssl,
      email_user: s.value.email.user, email_poll_interval: s.value.email.poll_interval,
      email_sender_whitelist: s.value.email.sender_whitelist,
      email_subject_prefix: s.value.email.subject_prefix,
      recon_enabled: s.value.recon.enabled, recon_interval_minutes: s.value.recon.interval_minutes,
      auto_backup_enabled: s.value.auto_backup.enabled, auto_backup_keep: s.value.auto_backup.keep,
      our_company: (s.value.our_company || '').trim(),
      recon_payment_tolerance_pct: Number((Number(s.value.recon_payment_pct || 0) / 100).toFixed(6)),
      bundle_merge_suggest_enabled: s.value.bundle.merge_suggest_enabled,
      bundle_merge_amount_tolerance: s.value.bundle.amount_tolerance_pct / 100,
      bundle_merge_date_window_days: s.value.bundle.date_window_days,
      update_check_enabled: !!s.value.update?.enabled,
      update_check_url: (s.value.update?.custom_url || '').trim(),
      host: s.value.host,
    }
    try {
      payload.watch_dirs = JSON.parse(JSON.stringify(watchDirsText.value.split('\n').map((x) => x.trim()).filter(Boolean)))
    } catch {
      ElMessage.error('监控目录格式异常，每行一个目录')
      saving.value = false
      return
    }
    if (newPwd.value !== '') payload.access_password = newPwd.value
    if (s.value.ai.api_key_input) { payload.ai_api_key = s.value.ai.api_key_input; s.value.ai.api_key_input = '' }
    if (s.value.email.password_input) { payload.email_password = s.value.email.password_input; s.value.email.password_input = '' }
    await http.put('/settings', payload)
    ElMessage.success('已保存并生效（监听地址在下次启动时生效）')
    newPwd.value = ''
    await load()
  } finally {
    saving.value = false
  }
}

async function pickDir(key: 'document_root' | 'inbox_root') {
  const path = await desktop.pickDirectory(key === 'document_root' ? '选择归档根目录' : '选择待整理目录',
    String(s.value[key] || ''))
  if (path) s.value[key] = path
}

async function testAi() {
  aiTesting.value = true
  try {
    // 后端超时由「超时（秒）」控制，前端再多给 15s，保证看到的是后端诊断而不是 axios 超时
    const timeout = Math.max(75000, (Number(s.value.ai.timeout) || 60) * 1000 + 15000)
    const r: any = await http.post('/settings/test/ai', null, { timeout })
    r.ok ? ElMessage.success(`AI 正常（${r.seconds}s）：${r.echo}`) : ElMessage.warning(r.detail || 'AI 未启用')
  } finally { aiTesting.value = false }
}

async function testEmailConn() {
  emailConnTesting.value = true
  try {
    const r: any = await http.post('/settings/test/email-connection')
    r.ok ? ElMessage.success(r.detail || '连接成功') : ElMessage.warning(r.detail || '未配置')
  } finally { emailConnTesting.value = false }
}

async function testEmail() {
  emailTesting.value = true
  try {
    const r: any = await http.post('/settings/test/email')
    r.ok ? ElMessage.success(r.new_attachments ? `已收取 ${r.new_attachments} 个新附件` : '连接正常，暂无新邮件附件') : ElMessage.warning(r.detail || '未配置')
  } finally { emailTesting.value = false }
}

async function refreshInventory() {
  inventory.value = await http.get('/backup/inventory')
}

function fmtBytes(bytes: number): string {
  const n = Number(bytes || 0)
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(2)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
}

async function createBackup(includeDocuments = false) {
  backupBusy.value = true
  try {
    const r: any = await http.post('/backup/create', { include_documents: includeDocuments })
    const msg = includeDocuments
      ? `已生成完整备份 ${r.filename}（归档 ${r.documents ?? 0}、待整理 ${r.inbox ?? 0}、回收站 ${r.recycle ?? 0}、台账 ${r.ledgers ?? 0}、样例 ${r.samples ?? 0}）`
      : `已生成数据库快照 ${r.filename}`
    ElMessage.success(msg)
    backups.value = await http.get('/backup/list')
    await refreshInventory()
  } finally {
    backupBusy.value = false
  }
}

async function downloadBackup(b: any) {
  const blob: any = await http.get(`/backup/download/${encodeURIComponent(b.filename)}`, { responseType: 'blob' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = b.filename
  a.click()
  URL.revokeObjectURL(url)
}

async function removeBackup(b: any) {
  await ElMessageBox.confirm(`删除备份「${b.filename}」？`, '删除备份', { type: 'warning' })
  await http.delete(`/backup/${encodeURIComponent(b.filename)}`)
  ElMessage.success('已删除')
  backups.value = await http.get('/backup/list')
}

const restoreFileInput = ref<HTMLInputElement>()
const restoreOpen = ref(false)
const restoreInspecting = ref(false)
const restoreSubmitting = ref(false)
const restoreReport = ref<any>(null)
const restoreSource = ref<{ type: 'existing'; filename: string } | { type: 'upload'; file: File } | null>(null)
const restoreIncludeDocs = ref(true)
const restoreConflictMode = ref<'overwrite' | 'skip'>('overwrite')
const restoreRoots = ref<Record<string, string>>({
  documents: '', inbox: '', recycle: '', ledgers: '', samples: '',
})
const AREA_LABELS: Record<string, string> = {
  documents: '归档区', inbox: '待整理区', recycle: '回收站', ledgers: '台账', samples: '样例',
}

async function runInspect() {
  if (!restoreSource.value) return
  restoreInspecting.value = true
  try {
    const targets: Record<string, string> = {}
    for (const [k, v] of Object.entries(restoreRoots.value)) {
      if (v && v.trim()) targets[k] = v.trim()
    }
    let rep: any
    if (restoreSource.value.type === 'existing') {
      rep = await http.post(`/backup/inspect/${encodeURIComponent(restoreSource.value.filename)}`, {
        include_documents: restoreIncludeDocs.value,
        target_roots: Object.keys(targets).length ? targets : null,
      })
    } else {
      const fd = new FormData()
      fd.append('file', restoreSource.value.file)
      fd.append('include_documents', String(restoreIncludeDocs.value))
      if (Object.keys(targets).length) fd.append('target_roots', JSON.stringify(targets))
      rep = await http.post('/backup/inspect', fd)
    }
    restoreReport.value = rep
    if (rep.target_roots) {
      restoreRoots.value = { ...restoreRoots.value, ...rep.target_roots }
    }
  } finally {
    restoreInspecting.value = false
  }
}

async function restore(b: any) {
  restoreSource.value = { type: 'existing', filename: b.filename }
  restoreIncludeDocs.value = !!b.include_documents
  restoreConflictMode.value = 'overwrite'
  restoreRoots.value = { documents: '', inbox: '', recycle: '', ledgers: '', samples: '' }
  restoreReport.value = null
  restoreOpen.value = true
  await runInspect()
}

function triggerRestoreUpload() {
  restoreFileInput.value?.click()
}

async function onRestoreUpload(e: Event) {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  restoreSource.value = { type: 'upload', file }
  restoreIncludeDocs.value = true
  restoreConflictMode.value = 'overwrite'
  restoreRoots.value = { documents: '', inbox: '', recycle: '', ledgers: '', samples: '' }
  restoreReport.value = null
  restoreOpen.value = true
  await runInspect()
}

async function pickRestoreRoot(area: string) {
  const picked = await desktop.pickDirectory(`选择${AREA_LABELS[area] || area}目录`, restoreRoots.value[area] || '')
  if (picked) {
    restoreRoots.value[area] = picked
    await runInspect()
  }
}

async function confirmRestore() {
  if (!restoreSource.value || !restoreReport.value?.space_ok) return
  restoreSubmitting.value = true
  try {
    const targets: Record<string, string> = {}
    for (const [k, v] of Object.entries(restoreRoots.value)) {
      if (v && v.trim()) targets[k] = v.trim()
    }
    let r: any
    if (restoreSource.value.type === 'existing') {
      r = await http.post(`/backup/restore/${encodeURIComponent(restoreSource.value.filename)}`, {
        include_documents: restoreIncludeDocs.value,
        target_roots: Object.keys(targets).length ? targets : null,
        conflict_mode: restoreConflictMode.value,
      })
    } else {
      const fd = new FormData()
      fd.append('file', restoreSource.value.file)
      fd.append('include_documents', String(restoreIncludeDocs.value))
      fd.append('conflict_mode', restoreConflictMode.value)
      if (Object.keys(targets).length) fd.append('target_roots', JSON.stringify(targets))
      r = await http.post('/backup/restore', fd)
    }
    restoreOpen.value = false
    const extra = r.pre_backup ? `（已先自动备份为 ${r.pre_backup}）` : ''
    ElMessage.success(`恢复完成：归档 ${r.restored_documents ?? 0} 份${extra}`)
    await load()
  } finally {
    restoreSubmitting.value = false
  }
}

onMounted(load)
onActivated(load)
</script>

<template>
  <div v-if="s" class="settings">
    <el-tabs v-model="tab" class="page-card">
      <el-tab-pane label="目录与归档" name="dirs">
        <el-form label-position="top" size="default">
          <div class="split split-2">
            <el-form-item label="归档根目录">
              <div class="row">
                <el-input v-model="s.document_root" />
                <el-button v-if="desktop.available" @click="pickDir('document_root')">浏览…</el-button>
              </div>
            </el-form-item>
            <el-form-item label="待整理目录（inbox）">
              <div class="row">
                <el-input v-model="s.inbox_root" />
                <el-button v-if="desktop.available" @click="pickDir('inbox_root')">浏览…</el-button>
              </div>
            </el-form-item>
          </div>
          <el-form-item label="归档结构模板">
            <TemplateField v-model="s.archive_template" mode="path"
                           :presets="archivePresets" :tokens="ARCHIVE_TOKENS" />
          </el-form-item>
          <el-form-item label="默认重命名模板">
            <TemplateField v-model="s.rename_template" mode="name"
                           :presets="RENAME_PRESETS" :tokens="RENAME_TOKENS" />
          </el-form-item>
          <div class="split split-2">
            <el-form-item label="回收站保留天数（0=永不自动清理）">
              <el-input-number v-model="s.recycle_retention_days" :min="0" :max="3650" />
            </el-form-item>
            <el-form-item label="识别 worker 进程数（重启后生效）">
              <el-input-number v-model="s.queue_worker_processes" :min="1" :max="4" />
              <div class="hint">每个进程同一时刻处理一个文件；增加进程会提升并发，也会增加 OCR、CPU 和磁盘负载。</div>
            </el-form-item>
            <el-form-item label="单文件上传上限 MB">
              <el-input-number v-model="s.max_upload_mb" :min="10" :max="2048" />
            </el-form-item>
            <el-form-item label="允许覆盖同名文件">
              <el-switch v-model="s.allow_overwrite" />
              <span class="hint" style="margin-left: 10px">关闭时重名自动 _001 编号，最安全</span>
            </el-form-item>
            <el-form-item label="整理外部目录时保留原文件">
              <el-switch v-model="s.keep_original_files" />
              <span class="hint" style="margin-left: 10px">开启时仅复制归档，不移动/改名/删除原位置文件；关闭则会直接移走原文件</span>
            </el-form-item>
          </div>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="置信度与阈值" name="threshold">
        <div class="split split-2">
          <div>
            <el-form label-position="top">
              <el-form-item label="自动归档阈值（≥ 直接归档）">
                <el-slider v-model="s.auto_archive_threshold" :min="0.5" :max="1" :step="0.01" show-input />
              </el-form-item>
              <el-form-item label="送审下限（< 直接留待整理）">
                <el-slider v-model="s.review_threshold" :min="0.3" :max="1" :step="0.01" show-input />
              </el-form-item>
              <el-form-item label="回款/付款容差（%）">
                <el-input-number v-model="s.recon_payment_pct" :min="0" :max="10" :step="0.1"
                                 :precision="1" show-input />
              </el-form-item>
            </el-form>
            <el-alert :closable="false" type="info"
                      title="介于两者之间的文档进入人工审核队列；看板里的「置信度分布」是调参依据。" />
            <el-alert class="tol-note" :closable="false" type="info"
                      title="回款容差只作用于「已收/已付 vs 应收/应付」；结算单与发票对合同金额仍按 0.5% 比对。银行手续费、尾差、分批到账常见，回款放宽到 1% 才不会天天刷屏。调成 0 表示分毫不差。" />
          </div>
          <el-form label-position="top">
            <el-form-item label="规则权重"><el-slider v-model="s.weights.rule" :min="0" :max="1" :step="0.05" show-input /></el-form-item>
            <el-form-item label="字段权重"><el-slider v-model="s.weights.field" :min="0" :max="1" :step="0.05" show-input /></el-form-item>
            <el-form-item label="关键词权重"><el-slider v-model="s.weights.keyword" :min="0" :max="1" :step="0.05" show-input /></el-form-item>
            <el-form-item label="AI 权重"><el-slider v-model="s.weights.ai" :min="0" :max="1" :step="0.05" show-input /></el-form-item>
          </el-form>
        </div>
        <div class="hint">未启用 AI 时，剩余权重自动归一化，纯规则 + OCR + 样例照样能自动归档。</div>
      </el-tab-pane>

      <el-tab-pane label="无人值守" name="auto">
        <div class="split split-2">
          <el-card class="sub" shadow="never">
            <template #header>
              目录监控 <el-switch v-model="s.watch.enabled" style="margin-left: 8px" />
              <span class="muted hint">轮询 {{ s.watch.interval }} 秒</span>
            </template>
            <el-input v-model="watchDirsText" type="textarea" :rows="4" placeholder="每行一个目录，如 D:\共享\incoming" />
            <div class="hint">新文件写完（稳定性窗口）后自动整理；系统忙时自动跳过本轮。</div>
            <div class="row" style="margin-top: 8px">
              <span class="muted">间隔秒数</span>
              <el-input-number v-model="s.watch.interval" size="small" :min="5" :max="600" />
              <el-tag size="small" :type="components?.watcher.running ? 'success' : 'info'">
                {{ components?.watcher.running ? '运行中' : '未运行' }}
              </el-tag>
            </div>
          </el-card>
          <el-card class="sub" shadow="never">
            <template #header>
              邮箱接收 <el-switch v-model="s.email.enabled" style="margin-left: 8px" />
              <el-button size="small" style="margin-left: 8px" :loading="emailConnTesting" @click="testEmailConn">测试连接</el-button>
              <el-button size="small" style="margin-left: 6px" :loading="emailTesting" @click="testEmail">立即收取</el-button>
            </template>
            <div class="split split-2">
              <el-input v-model="s.email.host" placeholder="imap.example.com" />
              <el-input v-model.number="s.email.port" placeholder="993" />
              <el-input v-model="s.email.user" placeholder="邮箱账号" />
              <el-input v-model="s.email.password_input" type="password" show-password
                        :placeholder="s.email.password_set ? '已保存（输入新值覆盖）' : '授权码/密码'" />
            </div>
            <div class="row" style="margin-top: 8px">
              <el-checkbox v-model="s.email.ssl">SSL</el-checkbox>
              <span class="muted">轮询</span>
              <el-input-number v-model="s.email.poll_interval" size="small" :min="30" :max="3600" />
              <el-tag size="small" :type="components?.email.running ? 'success' : 'info'">
                {{ components?.email.running ? '运行中' : '未运行' }}
              </el-tag>
            </div>
            <el-input v-model="s.email.sender_whitelist" size="small" style="margin-top: 8px"
                      placeholder="发件人白名单（逗号分隔，空=不限）" />
            <el-input v-model="s.email.subject_prefix" size="small" style="margin-top: 6px"
                      placeholder="主题路由前缀，如「整理」→ 邮件主题「整理[发票]: xx」" />
          </el-card>
          <el-card class="sub" shadow="never">
            <template #header>
              台账对账巡检 <el-switch v-model="s.recon.enabled" style="margin-left: 8px" />
            </template>
            <div class="row">
              <span class="muted">每</span>
              <el-input-number v-model="s.recon.interval_minutes" size="small" :min="10" :max="10080" />
              <span class="muted">分钟自动比对一次</span>
            </div>
            <div class="hint">上次巡检：{{ components?.recon.last_run || '尚未运行' }}</div>
          </el-card>
          <el-card class="sub" shadow="never">
            <template #header>
              文档归集 <el-switch v-model="s.bundle.merge_suggest_enabled" style="margin-left: 8px" />
            </template>
            <div class="hint" style="margin-bottom: 8px">
              同一合同号的销售合同、发票、结算单、提货单会自动归进一个业务包；这里控制「销售⇄采购」成对的合并建议。
            </div>
            <div class="row">
              <span class="muted">本公司名称</span>
              <el-input v-model="s.our_company" size="small" style="max-width: 420px"
                        placeholder="例：华山云创有限公司、子公司B有限公司（多个用逗号或顿号分隔）" />
            </div>
            <div class="hint" style="margin: 6px 0 8px">
              填了才分得清「我方 / 对方」（支持多个名称，用逗号、顿号或分号分隔）：业务包的客户取文中不是本公司的另一方，合并建议也按它判断是不是同一家公司。
              留空时按文中出现顺序猜，历史包可在<el-button link type="primary" size="small" @click="router.push('/bundles')">文档归集</el-button>点「重建归集」重算。
            </div>
            <div class="row">
              <span class="muted">金额相对差 ≤</span>
              <el-input-number v-model="s.bundle.amount_tolerance_pct" size="small" :min="0" :max="50"
                               :step="0.5" /> 
              <span class="muted">%，签订日期相距 ≤</span>
              <el-input-number v-model="s.bundle.date_window_days" size="small" :min="0" :max="365" />
              <span class="muted">天才给建议</span>
            </div>
            <div class="hint">必备单据清单在<el-button link type="primary" size="small" @click="router.push('/rules')">规则中心 → 归集与必备单据</el-button>里维护。</div>
          </el-card>
          <el-card class="sub" shadow="never">
            <template #header>
              盖章检测 <el-switch v-model="s.seal_detect_enabled" style="margin-left: 8px" />
            </template>
            <div class="hint">本地 HSV 算法识别红色印章，不上传、不联网。</div>
          </el-card>
        </div>
      </el-tab-pane>

      <el-tab-pane label="AI 与 OCR" name="ai">
        <div class="split split-2">
          <el-form label-position="top">
            <el-form-item label="启用 AI 辅助"><el-switch v-model="s.ai.enabled" /></el-form-item>
            <el-form-item label="Base URL（OpenAI 兼容）"><el-input v-model="s.ai.base_url" placeholder="https://api.example.com/v1" /></el-form-item>
            <el-form-item label="模型"><el-input v-model="s.ai.model" placeholder="gpt-4o-mini" /></el-form-item>
            <el-form-item label="API Key">
              <el-input v-model="s.ai.api_key_input" type="password" show-password
                        :placeholder="s.ai.api_key_set ? '已保存（输入新值覆盖）' : '留空=纯规则模式'" />
            </el-form-item>
            <el-form-item label="超时（秒）"><el-input-number v-model="s.ai.timeout" :min="5" :max="300" /></el-form-item>
            <el-form-item label="关闭深度思考"><el-switch v-model="s.ai.disable_thinking" /><span class="muted" style="margin-left: 8px">推理模型关掉思考通常快几十秒、省成本（部分中转站会忽略此参数）</span></el-form-item>
            <el-button :loading="aiTesting" @click="testAi">测试连接</el-button>
          </el-form>
          <el-form label-position="top">
            <el-form-item label="启用 OCR（扫描件/图片）"><el-switch v-model="s.ocr_enabled" /></el-form-item>
            <el-form-item label="单文件最多识别页数">
              <el-input-number v-model="s.ocr_max_pages" :min="1" :max="200" />
              <div class="hint">RapidOCR 本地 ONNX 推理，模型随应用打包，首次使用加载。</div>
            </el-form-item>
            <el-alert :closable="false" type="info" title="OCR 关闭时，纯文本 PDF 与已入库样例仍可正常自动归档。" />
          </el-form>
        </div>
      </el-tab-pane>

      <el-tab-pane label="安全与网络" name="security">
        <el-form label-position="top">
          <el-form-item label="监听地址">
            <el-radio-group v-model="s.host">
              <el-radio-button value="127.0.0.1">仅本机</el-radio-button>
              <el-radio-button value="0.0.0.0">局域网</el-radio-button>
            </el-radio-group>
            <div class="hint">桌面版默认仅本机；改局域网需重启应用，并且必须设置访问密码。</div>
          </el-form-item>
          <el-form-item label="访问密码">
            <el-input v-model="newPwd" style="max-width: 320px" type="password" show-password
                      :placeholder="s.access_password_set ? '已设置（留空不修改）' : '建议局域网模式设置'" />
          </el-form-item>
        </el-form>
        <el-alert :closable="false" type="success"
                  title="本版安全默认：SPA 静态托管带路径守卫；备份恢复防 zip-slip；会话令牌随机可过期；登录限速 8 次/分钟；预览只允许受管目录内的文件。" />
      </el-tab-pane>

      <el-tab-pane label="系统自检" name="check">
        <SelfCheckPanel />
      </el-tab-pane>

      <el-tab-pane label="本机诊断" name="diagnostics">
        <LocalDiagnosticsPanel />
      </el-tab-pane>

      <el-tab-pane label="备份与维护" name="backup">
        <div v-if="inventory" class="inv-box">
          <div class="row" style="justify-content: space-between; margin-bottom: 8px">
            <span class="hint">
              当前数据盘点：受管文件 <b>{{ inventory.total_files }}</b> 个（{{ fmtBytes(inventory.total_bytes) }}）·
              数据库 {{ fmtBytes(inventory.database?.size) }}（文档 {{ inventory.database?.doc_count ?? 0 }} 条，业务包 {{ inventory.database?.bundle_count ?? 0 }} 个）
            </span>
            <el-button size="small" @click="refreshInventory">刷新盘点</el-button>
          </div>
          <el-table :data="inventory.areas" size="small" style="margin-bottom: 10px">
            <el-table-column prop="label" label="区域" width="90" />
            <el-table-column prop="file_count" label="文件数" width="80" />
            <el-table-column label="容量" width="110">
              <template #default="{ row }">{{ fmtBytes(row.total_bytes) }}</template>
            </el-table-column>
            <el-table-column label="目录路径" min-width="220">
              <template #default="{ row }"><span class="mono muted">{{ row.root }}</span></template>
            </el-table-column>
          </el-table>
          <el-alert v-if="inventory.external_docs?.length" type="warning" :closable="false" style="margin-bottom: 8px"
                    :title="`有 ${inventory.external_docs.length} 份外部目录原件不在受管目录内，不会打入完整备份包`">
            <div class="hint">{{ inventory.external_note }}</div>
            <div v-for="d in inventory.external_docs.slice(0, 5)" :key="d.id" class="mono hint">
              #{{ d.id }} {{ d.filename }} → {{ d.path }}
            </div>
          </el-alert>
          <el-alert v-if="inventory.missing_docs?.length || inventory.missing_recycle?.length" type="warning" :closable="false" style="margin-bottom: 8px"
                    :title="`发现 ${(inventory.missing_docs?.length || 0) + (inventory.missing_recycle?.length || 0)} 条磁盘缺失记录，打包将自动跳过这些缺失文件`" />
        </div>
        <div class="row" style="margin-bottom: 10px">
          <el-button plain :loading="backupBusy" @click="createBackup(false)">仅备份数据库</el-button>
          <el-button type="primary" :loading="backupBusy" @click="createBackup(true)">完整备份（含全部原件）</el-button>
          <el-button plain @click="triggerRestoreUpload">上传备份包恢复</el-button>
          <input ref="restoreFileInput" type="file" accept=".zip" hidden @change="onRestoreUpload" />
          <span class="muted hint">
            每日自动备份仅保存数据库快照：{{ s.auto_backup.enabled ? `开启（保留 ${s.auto_backup.keep} 份）` : '关闭' }}
          </span>
        </div>
        <el-table :data="backups" size="small" max-height="320">
          <el-table-column prop="filename" label="备份文件" min-width="200" />
          <el-table-column label="类型" width="110">
            <template #default="{ row }">
              <el-tag size="small" :type="row.include_documents ? 'success' : 'info'">
                {{ row.include_documents ? '完整备份' : '数据库快照' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="包内文件" min-width="150" class-name="col-lg" label-class-name="col-lg">
            <template #default="{ row }">
              <span v-if="row.include_documents && row.counts" class="hint muted">
                归档 {{ row.counts.documents || 0 }} / 待整 {{ row.counts.inbox || 0 }} / 回收 {{ row.counts.recycle || 0 }}
              </span>
              <span v-else class="hint muted">仅数据库与配置</span>
            </template>
          </el-table-column>
          <el-table-column label="时间" width="150" class-name="col-lg" label-class-name="col-lg">
            <template #default="{ row }"><span class="mono muted">{{ fmtTime(row.created_at) }}</span></template>
          </el-table-column>
          <el-table-column label="大小" width="100" class-name="col-md" label-class-name="col-md">
            <template #default="{ row }">{{ fmtBytes(row.size) }}</template>
          </el-table-column>
          <el-table-column label="操作" width="180" fixed="right">
            <template #default="{ row }">
              <el-button size="small" text @click="restore(row)">恢复</el-button>
              <el-button size="small" text @click="downloadBackup(row)">下载</el-button>
              <el-button size="small" text type="danger" @click="removeBackup(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>

        <el-dialog v-model="restoreOpen" title="恢复前核对与目标目录" width="680px">
          <div v-loading="restoreInspecting">
            <template v-if="restoreReport">
              <el-descriptions :column="2" border size="small" style="margin-bottom: 10px">
                <el-descriptions-item label="备份包">{{ restoreReport.filename }}</el-descriptions-item>
                <el-descriptions-item label="打包时间">{{ fmtTime(restoreReport.created_at) }}</el-descriptions-item>
                <el-descriptions-item label="来源版本">{{ restoreReport.app_version || '旧版' }}</el-descriptions-item>
                <el-descriptions-item label="校验结果">
                  <el-tag size="small" type="success">数据库 {{ restoreReport.db_integrity }}</el-tag>
                  <el-tag v-if="restoreReport.manifest_verified" size="small" type="success" style="margin-left: 6px">SHA256 通过</el-tag>
                </el-descriptions-item>
                <el-descriptions-item label="需要空间">{{ fmtBytes(restoreReport.required_bytes) }}</el-descriptions-item>
                <el-descriptions-item label="目标盘可用">
                  <span :style="{ color: restoreReport.space_ok ? '' : 'var(--el-color-danger)' }">
                    {{ fmtBytes(restoreReport.free_bytes) }}
                  </span>
                </el-descriptions-item>
              </el-descriptions>

              <el-alert v-if="restoreReport.version_warning" type="warning" :closable="false" style="margin-bottom: 8px"
                        :title="restoreReport.version_warning" />
              <el-alert v-if="!restoreReport.space_ok" type="error" :closable="false" style="margin-bottom: 8px"
                        title="目标磁盘可用空间不足，无法恢复，请更换空间充足的目标目录或清理磁盘" />
              <el-alert v-if="restoreReport.external_docs?.length" type="warning" :closable="false" style="margin-bottom: 8px"
                        :title="`原备份含 ${restoreReport.external_docs.length} 份未打包的外部目录原件，换机后需手工复制原目录`" />

              <div v-if="restoreReport.include_documents" style="margin-bottom: 10px">
                <div class="row" style="margin-bottom: 8px">
                  <el-checkbox v-model="restoreIncludeDocs" @change="runInspect">同时恢复包内全部文件（含目录路径重定位）</el-checkbox>
                </div>
                <div v-if="restoreIncludeDocs">
                  <div class="row" style="justify-content: space-between; margin-bottom: 6px">
                    <span class="hint"><b>目标目录（换机可重选）</b></span>
                    <el-button size="small" @click="runInspect">重新核对</el-button>
                  </div>
                  <div v-for="(label, key) in AREA_LABELS" :key="key" class="row" style="margin-bottom: 6px">
                    <span class="muted" style="width: 68px">{{ label }}</span>
                    <el-input v-model="restoreRoots[key]" size="small" style="flex: 1" />
                    <el-button v-if="desktop.available" size="small" @click="pickRestoreRoot(key)">选择…</el-button>
                  </div>
                  <div class="row" style="margin-top: 8px">
                    <span class="hint">同路径冲突（{{ restoreReport.conflict_count }} 个，内容不同 {{ restoreReport.diff_conflict_count }} 个）：</span>
                    <el-radio-group v-model="restoreConflictMode" size="small">
                      <el-radio-button value="overwrite">覆盖目标文件</el-radio-button>
                      <el-radio-button value="skip">跳过已存在文件</el-radio-button>
                    </el-radio-group>
                  </div>
                  <el-table v-if="restoreReport.conflicts?.length" :data="restoreReport.conflicts.slice(0, 50)"
                            size="small" max-height="140" style="margin-top: 6px">
                    <el-table-column prop="area" label="区域" width="85" />
                    <el-table-column prop="rel" label="相对路径" min-width="200" />
                    <el-table-column label="状态" width="90">
                      <template #default="{ row }">
                        <el-tag size="small" :type="row.same_content ? 'info' : 'warning'">
                          {{ row.same_content ? '内容相同' : '将被替换' }}
                        </el-tag>
                      </template>
                    </el-table-column>
                  </el-table>
                </div>
              </div>
              <div class="hint muted">恢复开始后将暂停其他写入操作，并在暂存校验通过后再切换，失败会自动回滚。</div>
            </template>
          </div>
          <template #footer>
            <el-button @click="restoreOpen = false">取消</el-button>
            <el-button type="primary" :loading="restoreSubmitting"
                       :disabled="restoreInspecting || !restoreReport?.space_ok"
                       @click="confirmRestore">确认恢复</el-button>
          </template>
        </el-dialog>
      </el-tab-pane>

      <el-tab-pane label="关于" name="about">
        <el-descriptions v-if="info" :column="2" border size="small">
          <el-descriptions-item label="版本">{{ info.version }}</el-descriptions-item>
          <el-descriptions-item label="运行形态">{{ info.frozen ? '桌面版 DocFlow.exe' : '源码运行' }}</el-descriptions-item>
          <el-descriptions-item label="系统">{{ info.os }}</el-descriptions-item>
          <el-descriptions-item label="Python">{{ info.python }}</el-descriptions-item>
          <el-descriptions-item label="数据目录" :span="2"><span class="mono">{{ info.data_dir }}</span></el-descriptions-item>
          <el-descriptions-item label="资源目录" :span="2"><span class="mono">{{ info.resource_dir }}</span></el-descriptions-item>
          <el-descriptions-item label="配置文件" :span="2"><span class="mono">{{ info.env_file }}</span></el-descriptions-item>
          <el-descriptions-item label="界面资源">{{ info.frontend_bundled ? '已内置' : '缺失' }}</el-descriptions-item>
          <el-descriptions-item label="磁盘剩余">{{ (info.data_free_mb / 1024).toFixed(1) }} GB</el-descriptions-item>
        </el-descriptions>
        <div class="hint" style="margin-top: 10px">
          DocFlow 完全本地运行：文档不出机器；AI 仅在你填写 Base URL 时才会调用外部接口。
        </div>
        <el-card shadow="never" class="sub" style="margin-top: 14px">
          <template #header>
            <div class="row" style="justify-content: space-between">
              <span><b>版本更新检测</b></span>
              <div class="row">
                <el-tag v-if="updateInfo?.has_update" type="warning" size="small">
                  发现新版本 {{ updateInfo.tag || `v${updateInfo.latest_version}` }}
                </el-tag>
                <el-tag v-else-if="updateInfo?.ok" type="success" size="small">已是最新版本</el-tag>
                <el-button size="small" :loading="checkingUpdate" @click="checkForUpdates({ force: true })">
                  立即检查更新
                </el-button>
                <el-button v-if="updateInfo?.has_update" size="small" type="primary" plain
                           @click="openDownload(updateInfo.recommended_asset?.download_url || updateInfo.release_url)">
                  前往下载
                </el-button>
              </div>
            </div>
          </template>
          <el-form label-position="top" size="default">
            <el-form-item label="启动时自动检查更新">
              <el-switch v-model="s.update.enabled" />
              <span class="hint" style="margin-left: 10px">仅检查 GitHub 官方发布的最新版本号，不上传任何本地数据（6 小时缓存，离线静默）。</span>
            </el-form-item>
            <el-form-item label="自定义更新源地址（可选）">
              <el-input v-model="s.update.custom_url"
                        placeholder="留空使用官方 GitHub Releases；支持 GitHub Releases API 或 release/latest.json 地址" />
            </el-form-item>
          </el-form>
        </el-card>
      </el-tab-pane>
    </el-tabs>

    <div class="save-bar">
      <el-button size="large" type="primary" :loading="saving" @click="save">保存设置</el-button>
    </div>
  </div>
</template>

<style scoped>
.row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.hint { font-size: 12px; color: var(--el-text-color-secondary); line-height: 1.6; }
.sub { margin-bottom: 10px; }
.settings { padding-bottom: 30px; }
.save-bar { position: sticky; bottom: 0; display: flex; justify-content: flex-end; gap: 10px;
  padding: 10px 0 14px; background: linear-gradient(transparent, var(--df-bg) 40%); }
.split-2 { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); }
.tol-note { margin-top: 10px; }
.tol-note :deep(.el-alert__title) { line-height: 1.6; }
@media (max-width: 900px) { .split-2 { grid-template-columns: minmax(0, 1fr); } }
</style>
