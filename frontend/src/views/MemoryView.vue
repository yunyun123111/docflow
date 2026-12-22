<script setup lang="ts">
import { Upload } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onActivated, onMounted, ref } from 'vue'
import http from '../api/client'
import { fmtTime } from '../utils/format'

const samples = ref<any[]>([])
const templates = ref<any[]>([])
const cats = ref<any[]>([])
const metrics = ref<any>(null)
const suggestions = ref<any[]>([])
const snapshots = ref<any[]>([])
const namingPatterns = ref<any[]>([])
const namingLoading = ref(false)
const namingBackfilling = ref(false)
const sampleLoading = ref(false)
const tplLoading = ref(false)
const learning = ref(false)
const backfilling = ref(false)
const evalDialog = ref(false)
const evalLoading = ref(false)
const evalResult = ref<any>(null)
const evalTarget = ref<any>(null)
const picked = ref<File | null>(null)
const form = ref({ document_type: '', category_id: null as number | null })

const featureDialog = ref(false)
const features = ref<any>(null)

const leafCats = computed(() => cats.value.filter((c: any) => c.path && c.path.includes('/')))

async function loadSamples() {
  sampleLoading.value = true
  try { samples.value = await http.get('/memory/samples') as any } finally { sampleLoading.value = false }
}
async function loadTemplates() {
  tplLoading.value = true
  try { templates.value = await http.get('/memory/templates') as any } finally { tplLoading.value = false }
}
async function loadCats() { cats.value = await http.get('/categories/flat') as any }
async function loadMetrics() { metrics.value = await http.get('/memory/metrics') as any }
async function loadSuggestions() { suggestions.value = await http.get('/rules/learning/suggestions') as any }
async function loadSnapshots() { snapshots.value = await http.get('/memory/snapshots') as any }
async function loadNaming() {
  namingLoading.value = true
  try { namingPatterns.value = await http.get('/memory/naming') as any } finally { namingLoading.value = false }
}

const NAMING_SOURCE_CN: Record<string, string> = { rename: '手改重命名', backfill: '历史回填', manual: '手动改写' }

async function runNamingBackfill() {
  namingBackfilling.value = true
  try {
    const r: any = await http.post('/memory/naming/backfill')
    const skipped = Object.entries(r.skipped || {}).map(([k, v]) => `${k} ${v} 份`).join('，')
    ElMessage.success(`已扫描 ${r.scanned} 份归档文件，新学到 ${r.created} 条命名格式` + (skipped ? `；跳过：${skipped}` : ''))
    await loadNaming()
  } finally { namingBackfilling.value = false }
}

async function toggleNaming(row: any) {
  await http.patch(`/memory/naming/${row.id}`, { enabled: row.enabled })
  await loadNaming()
}

async function editNaming(row: any) {
  const { value } = await ElMessageBox.prompt(
    '可用占位符：{date} {contract_no} {amount} {company} {counterparty} {doc_no} {title} {type} {category} {year} {month}；公司可用 :short、金额可用 :int/:round、日期可用 :dashed/:cn。',
    `「${row.document_type || '通用'}」的命名格式`, {
      inputValue: row.pattern,
      inputPattern: /\{[^{}]+\}/,
      inputErrorMessage: '至少包含一个占位符，例如 {contract_no}_{date}',
    }).catch(() => ({ value: null }))
  if (value === null || !String(value).trim()) return
  await http.patch(`/memory/naming/${row.id}`, { pattern: String(value).trim() })
  ElMessage.success('命名格式已更新，后续同类文件按新格式命名')
  await loadNaming()
}

async function removeNaming(row: any) {
  try {
    await ElMessageBox.confirm(`删除「${row.document_type || '通用'}」的命名格式「${row.pattern}」？该类型会回到按类型模板或默认模板命名。`, '删除命名格式', { type: 'warning' })
  } catch { return }
  await http.delete(`/memory/naming/${row.id}`)
  ElMessage.success('已删除')
  await loadNaming()
}

async function evaluateSuggestion(s: any) {
  const candidate = {
    name: `学习:${s.keyword}`,
    pattern: s.keyword,
    match_type: 'keyword',
    field: 'any',
    category_id: s.category_id,
    document_type: s.document_type || '',
    confidence: s.confidence || 0.7,
    priority: 100,
    enabled: true,
  }
  evalTarget.value = { label: `采纳学习建议「${s.keyword}」`, candidate_rule: candidate }
  evalResult.value = null
  evalDialog.value = true
  evalLoading.value = true
  try {
    evalResult.value = await http.post('/memory/evaluate', { candidate_rule: candidate, action: 'test' })
  } finally {
    evalLoading.value = false
  }
}

async function applyEvaluated() {
  if (!evalTarget.value) return
  await http.post('/memory/evaluate/apply', {
    candidate_rule: evalTarget.value.candidate_rule,
    label: evalTarget.value.label,
    action: 'apply',
  })
  evalDialog.value = false
  ElMessage.success('已保存配置快照并启用新规则')
  await refreshAll()
}

async function saveManualSnapshot() {
  const { value } = await ElMessageBox.prompt('快照说明', '保存配置快照', {
    inputValue: '手动保存配置快照',
    inputPattern: /\S+/,
    inputErrorMessage: '请输入快照说明',
  }).catch(() => ({ value: '' }))
  if (!value) return
  await http.post('/memory/snapshots', { label: value })
  ElMessage.success('已保存配置快照')
  await loadSnapshots()
}

async function restoreSnapshot(row: any) {
  await ElMessageBox.confirm(
    `恢复到快照「${row.label}」？不会改写已有档案文件和记录，后续识别与试算将按旧配置执行。`,
    '撤回 / 恢复旧配置',
    { type: 'warning', confirmButtonText: '确认恢复' },
  )
  await http.post(`/memory/snapshots/${row.id}/restore`)
  ElMessage.success('已恢复到所选配置快照（旧档案未改动）')
  await refreshAll()
}

const pct = (v: number | null | undefined) => (v == null ? '—' : `${(Number(v) * 100).toFixed(1)}%`)

function onFile(file: any) {
  picked.value = file.raw || null
  // 文件名往往就是「销售合同-最终版(2).pdf」这种，顺手填进类型栏省一次输入
  if (!form.value.document_type && file.name) {
    form.value.document_type = String(file.name).replace(/\.[^.]+$/, '').slice(0, 20)
  }
}

async function learn() {
  if (!picked.value) { ElMessage.warning('请先选择样本文件'); return }
  if (!form.value.document_type.trim()) { ElMessage.warning('请填写文档类型'); return }
  learning.value = true
  try {
    const fd = new FormData()
    fd.append('file', picked.value)
    fd.append('document_type', form.value.document_type.trim())
    if (form.value.category_id) fd.append('category_id', String(form.value.category_id))
    await http.post('/memory/samples', fd)
    ElMessage.success('已学会这份版式，同类文件以后自动归档')
    picked.value = null
    form.value = { document_type: '', category_id: null }
    await loadSamples()
  } catch { /* toast */ } finally { learning.value = false }
}

async function toggleSample(row: any) {
  await http.patch(`/memory/samples/${row.id}`, { enabled: row.enabled })
  await loadSamples()
}

async function removeSample(row: any) {
  try {
    await ElMessageBox.confirm(`删除「${row.document_type}」的格式样本？删除后同版式文件要重新确认一次。`, '删除样本', { type: 'warning' })
  } catch { return }
  await http.delete(`/memory/samples/${row.id}`)
  ElMessage.success('已删除')
  await loadSamples()
}

async function showFeatures(row: any) {
  features.value = await http.get(`/memory/samples/${row.id}/features`)
  featureDialog.value = true
}

async function runBackfill() {
  backfilling.value = true
  try {
    const r: any = await http.post('/memory/samples/backfill')
    ElMessage.success(`已补全 ${r.updated} 份老样本的版式特征` + (r.skipped?.length ? `，${r.skipped.length} 份读不出正文已跳过` : ''))
    await loadSamples()
  } finally { backfilling.value = false }
}

async function toggleTemplate(row: any) {
  await http.patch(`/memory/templates/${row.id}`, { enabled: row.enabled })
  await loadTemplates()
}

async function editFields(row: any) {
  const { value } = await ElMessageBox.prompt(
    '逗号分隔。只有这些字段都提得出来，模板才会放行自动归档。', `「${row.document_type}」的关键字段`,
    { inputValue: (row.require_fields || []).join('，') })
  if (value === null) return
  const fields = String(value).split(/[,，]/).map((x: string) => x.trim()).filter(Boolean)
  if (!fields.length) { ElMessage.warning('至少要留一个字段'); return }
  await http.patch(`/memory/templates/${row.id}`, { require_fields: fields })
  ElMessage.success('已保存')
  await loadTemplates()
}

async function removeTemplate(row: any) {
  try {
    await ElMessageBox.confirm(`删除「${row.document_type}」的识别模板？该类型会回到人工审核。`, '删除模板', { type: 'warning' })
  } catch { return }
  await http.delete(`/memory/templates/${row.id}`)
  ElMessage.success('已删除')
  await loadTemplates()
}

function refreshAll() { loadCats(); loadSamples(); loadTemplates(); loadMetrics(); loadSuggestions(); loadSnapshots(); loadNaming() }
onMounted(refreshAll)
onActivated(refreshAll)
</script>

<template>
  <el-card shadow="never" class="mb14">
    <template #header>
      <div class="head">
        <span>学习质量评估（按单据类型统计）</span>
        <el-button size="small" @click="loadMetrics">刷新统计</el-button>
      </div>
    </template>
    <div v-if="metrics?.summary" class="row mb8">
      <el-tag>总文档 {{ metrics.summary.total_docs }}</el-tag>
      <el-tag type="info">自动归档 {{ metrics.summary.auto_archived_total }}</el-tag>
      <el-tag :type="metrics.summary.auto_archive_error_rate > 0.1 ? 'danger' : 'success'">
        自动归档错误率 {{ pct(metrics.summary.auto_archive_error_rate) }}
      </el-tag>
      <el-tag type="success">关键字段正确率 {{ pct(metrics.summary.key_field_accuracy) }}</el-tag>
      <el-tag type="warning">人工修正 {{ metrics.summary.manual_correction_count }} 次</el-tag>
      <el-tag type="info">识别运行 {{ metrics.summary.recognition_runs || 0 }} 次</el-tag>
      <el-tag type="warning">OCR 失败 {{ pct(metrics.summary.ocr_failure_rate) }}</el-tag>
      <el-tag type="success">人工确认准确率 {{ pct(metrics.summary.human_confirmed_accuracy) }}</el-tag>
      <el-tag>平均处理 {{ ((metrics.summary.avg_duration_ms || 0) / 1000).toFixed(2) }} 秒</el-tag>
    </div>
    <el-table :data="metrics?.by_type || []" size="small">
      <el-table-column prop="document_type" label="单据类型" width="140" />
      <el-table-column prop="doc_count" label="文档数" width="80" />
      <el-table-column prop="auto_archived_total" label="自动归档" width="90" />
      <el-table-column label="自动归档错误率" width="130">
        <template #default="{ row }">
          {{ pct(row.auto_archive_error_rate) }}
          <span v-if="row.auto_archived_errors" class="muted small">({{ row.auto_archived_errors }}/{{ row.auto_archived_total }})</span>
        </template>
      </el-table-column>
      <el-table-column label="关键字段正确率" width="130">
        <template #default="{ row }">{{ pct(row.key_field_accuracy) }}</template>
      </el-table-column>
      <el-table-column label="人工修正次数" min-width="180">
        <template #default="{ row }">
          <b>{{ row.manual_correction_count }}</b>
          <span v-if="row.manual_correction_count" class="muted small">
            （分类 {{ row.category_corrections }} / 字段 {{ row.field_corrections }} / 撤销 {{ row.undo_count }}）
          </span>
        </template>
      </el-table-column>
      <el-table-column prop="recognition_runs" label="识别次数" width="90" />
      <el-table-column label="OCR 失败率" width="105">
        <template #default="{ row }">{{ pct(row.ocr_failure_rate) }}（{{ row.ocr_failures }}/{{ row.ocr_attempted }}）</template>
      </el-table-column>
      <el-table-column label="确认准确率" width="110">
        <template #default="{ row }">{{ pct(row.human_confirmed_accuracy) }}（{{ row.human_confirmed }} 份）</template>
      </el-table-column>
      <el-table-column label="修正率" width="90">
        <template #default="{ row }">{{ pct(row.manual_correction_rate) }}</template>
      </el-table-column>
      <el-table-column label="平均时长" width="100">
        <template #default="{ row }">{{ ((row.avg_duration_ms || 0) / 1000).toFixed(2) }} 秒</template>
      </el-table-column>
    </el-table>
  </el-card>

  <el-card shadow="never" class="mb14">
    <template #header>
      <div class="head">
        <span>候选学习建议（先试算再启用）</span>
      </div>
    </template>
    <el-table v-if="suggestions.length" :data="suggestions" size="small">
      <el-table-column prop="keyword" label="关键词" width="160" />
      <el-table-column prop="document_type" label="单据类型" width="120" />
      <el-table-column prop="category_path" label="建议分类" min-width="160" />
      <el-table-column prop="count" label="纠错次数" width="90" />
      <el-table-column prop="confidence" label="置信度" width="80" />
      <el-table-column label="操作" width="140">
        <template #default="{ row }">
          <el-button size="small" type="primary" plain @click="evaluateSuggestion(row)">试算影响</el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-empty v-else description="暂无待评估的纠错学习建议" :image-size="50" />
  </el-card>

  <el-card shadow="never" class="mb14">
    <template #header>
      <div class="head">
        <span>规则与学习配置快照（停用 / 撤回 / 恢复旧配置）</span>
        <el-button size="small" @click="saveManualSnapshot">保存当前快照</el-button>
      </div>
    </template>
    <div class="desc">
      修改或采纳规则前会自动保存配置快照。撤回或恢复旧配置时，<strong>旧档案文件和记录不会被批量改写</strong>，同一测试集将立即重现旧版识别结果。
    </div>
    <el-table :data="snapshots" size="small" max-height="260">
      <el-table-column prop="id" label="版本" width="70" />
      <el-table-column prop="label" label="变更说明" min-width="180" />
      <el-table-column prop="rule_count" label="规则数" width="80" />
      <el-table-column label="保存时间" width="160">
        <template #default="{ row }"><span class="mono small muted">{{ fmtTime(row.created_at, true) }}</span></template>
      </el-table-column>
      <el-table-column label="状态" width="90">
        <template #default="{ row }">
          <el-tag v-if="row.reverted_at" size="small" type="info">已撤回</el-tag>
          <el-tag v-else size="small" type="success">可恢复</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="130">
        <template #default="{ row }">
          <el-button size="small" text type="primary" @click="restoreSnapshot(row)">恢复此版本</el-button>
        </template>
      </el-table-column>
    </el-table>
  </el-card>

  <el-card shadow="never" class="mb14">
    <template #header>
      <div class="head">
        <span>格式样本（主动学习 · 版式记忆）</span>
        <el-button size="small" :loading="backfilling" @click="runBackfill">补全老样本特征</el-button>
      </div>
    </template>
    <div class="desc">
      上传一份清晰、典型的文档作为样本，系统本地学习它的版式指纹（关键词 + 结构 + 字段锚点）。
      之后遇到<strong>名字完全模糊、但版式相同</strong>的文件，直接自动归档，纯本地、零 AI 消耗。
    </div>
    <div class="row">
      <el-upload :auto-upload="false" :show-file-list="false" :limit="1" @change="onFile">
        <el-button>选择样本文件</el-button>
      </el-upload>
      <el-input v-model="form.document_type" placeholder="文档类型，如：销售合同" style="width: 200px" />
      <el-select v-model="form.category_id" placeholder="归档分类" clearable filterable style="width: 220px">
        <el-option v-for="c in leafCats" :key="c.id" :label="c.path" :value="c.id" />
      </el-select>
      <el-button type="primary" :loading="learning" @click="learn">学习样本</el-button>
      <span v-if="picked" class="file">已选：{{ picked.name }}</span>
    </div>
    <el-table :data="samples" size="small" v-loading="sampleLoading" class="mt10">
      <el-table-column prop="document_type" label="文档类型" width="150" />
      <el-table-column label="归档分类" width="170">
        <template #default="{ row }">{{ row.category_path || '按规则判定' }}</template>
      </el-table-column>
      <el-table-column prop="name" label="样本文件" min-width="180" show-overflow-tooltip />
      <el-table-column label="特征" width="180">
        <template #default="{ row }">
          <span v-if="row.learned" class="muted small">
            {{ row.summary.labels }}词 / {{ row.summary.grams }}gram / {{ row.summary.fields.length }}字段
          </span>
          <el-tag v-else size="small" type="warning">只有精确指纹</el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="usage_count" label="命中" width="70" />
      <el-table-column label="启用" width="70">
        <template #default="{ row }"><el-switch v-model="row.enabled" size="small" @change="toggleSample(row)" /></template>
      </el-table-column>
      <el-table-column label="操作" width="120">
        <template #default="{ row }">
          <el-button size="small" text :disabled="!row.learned" @click="showFeatures(row)">特征</el-button>
          <el-button size="small" text type="danger" @click="removeSample(row)">删</el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-empty v-if="!sampleLoading && !samples.length" description="还没有格式样本，上传一份清晰文档开始学习" :image-size="60" />
    <div v-else class="muted small mt8">
      审核页勾选「存为样例」也会往这里加一条；命中 {{ samples.reduce((a, b) => a + b.usage_count, 0) }} 次。
    </div>
  </el-card>

  <el-card shadow="never" class="mb14">
    <template #header>
      <div class="head"><span>已学习的识别模板（自动积累 · 字段记忆）</span></div>
    </template>
    <div class="desc">
      人工审核确认归档后，系统会记住该类型文件的归档方式；下次再遇<strong>同类型且关键字段齐全</strong>的文件，
      自动归档、不进人工审核、不耗 AI。可在此停用或删除模板。
    </div>
    <el-table :data="templates" size="small" v-loading="tplLoading">
      <el-table-column prop="document_type" label="文档类型" width="150" />
      <el-table-column label="归档分类" min-width="150">
        <template #default="{ row }">{{ row.category_path || '按规则判定' }}</template>
      </el-table-column>
      <el-table-column label="关键字段" min-width="220">
        <template #default="{ row }">
          <el-tag v-for="f in row.require_fields" :key="f" size="small" class="mr4">{{ f }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="usage_count" label="已自动归档" width="100" />
      <el-table-column label="启用" width="70">
        <template #default="{ row }"><el-switch v-model="row.enabled" size="small" @change="toggleTemplate(row)" /></template>
      </el-table-column>
      <el-table-column label="操作" width="120">
        <template #default="{ row }">
          <el-button size="small" text @click="editFields(row)">改字段</el-button>
          <el-button size="small" text type="danger" @click="removeTemplate(row)">删</el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-empty v-if="!tplLoading && !templates.length" description="暂无模板——确认归档后会在这里自动生成" :image-size="60" />
  </el-card>

  <el-card shadow="never" class="mb14">
    <template #header>
      <div class="head">
        <span>已学到的命名格式（重命名自动学习 · 命名记忆）</span>
        <el-button size="small" :loading="namingBackfilling" @click="runNamingBackfill">从历史归档文件名回填</el-button>
      </div>
    </template>
    <div class="desc">
      在文档库或审核页<strong>手动改一次文件名</strong>，系统就会从你改好的名字里反推命名格式（例如 <code>{contract_no}_{date}</code>），
      按单据类型记一票；以后同类型的新文件自动按<strong>票数最高</strong>的格式命名，优先级高于「按类型模板」和默认模板。
      已经手动改过名的历史归档，可点右上角「从历史归档文件名回填」一并学会。表格里可停用、改写或删除格式。
    </div>
    <el-table :data="namingPatterns" size="small" v-loading="namingLoading">
      <el-table-column label="单据类型" width="130">
        <template #default="{ row }">{{ row.document_type || '通用' }}</template>
      </el-table-column>
      <el-table-column label="命名格式" min-width="220">
        <template #default="{ row }">
          <span class="mono">{{ row.pattern }}</span>
          <el-tag v-if="row.is_active" size="small" type="success" class="ml6">当前生效</el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="preview" label="示例（最近一次）" min-width="220" show-overflow-tooltip />
      <el-table-column prop="support" label="票数" width="70" />
      <el-table-column prop="usage_count" label="已命名" width="80" />
      <el-table-column label="来源" width="105">
        <template #default="{ row }">{{ NAMING_SOURCE_CN[row.source] || row.source }}</template>
      </el-table-column>
      <el-table-column label="启用" width="70">
        <template #default="{ row }"><el-switch v-model="row.enabled" size="small" @change="toggleNaming(row)" /></template>
      </el-table-column>
      <el-table-column label="操作" width="125">
        <template #default="{ row }">
          <el-button size="small" text @click="editNaming(row)">改格式</el-button>
          <el-button size="small" text type="danger" @click="removeNaming(row)">删</el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-empty v-if="!namingLoading && !namingPatterns.length" description="还没有学到的命名格式：手动改一次文件名，或点「从历史归档文件名回填」" :image-size="60" />
  </el-card>

  <el-dialog v-model="featureDialog" title="这份样本学到的版式特征" width="640px">
    <template v-if="features">
      <div class="muted small mb8">
        正文 {{ features.stats.chars || 0 }} 字 / {{ features.stats.lines || 0 }} 行，数字占比 {{ features.stats.digit_ratio || 0 }}。
        新文件要覆盖下面这些特征到 68% 以上才会被认成同一版式。
      </div>
      <div class="lbl">业务标签词</div>
      <div class="tags">
        <el-tag v-for="x in features.labels" :key="x.word" size="small" class="mr4">{{ x.word }} ×{{ x.count }}</el-tag>
      </div>
      <div class="lbl mt10">结构 2-gram</div>
      <div class="tags">
        <el-tag v-for="x in features.grams" :key="x.gram" size="small" type="info" class="mr4">{{ x.gram }} ×{{ x.count }}</el-tag>
      </div>
      <div class="lbl mt10">字段锚点</div>
      <div class="tags">
        <el-tag v-for="f in features.anchors" :key="f" size="small" type="success" class="mr4">{{ f }}</el-tag>
        <span v-if="!features.anchors.length" class="muted small">这份样本没提出结构化字段</span>
      </div>
    </template>
  </el-dialog>

  <el-dialog v-model="evalDialog" :title="evalTarget?.label || '历史样本试算结果'" width="820px">
    <div v-loading="evalLoading">
      <template v-if="evalResult">
        <div class="row mb8">
          <el-tag>测试样本 {{ evalResult.total_tested }} 份</el-tag>
          <el-tag type="info">命中 {{ evalResult.hit_count }} 份（{{ pct(evalResult.hit_rate) }}）</el-tag>
          <el-tag type="warning">结果变化 {{ evalResult.changed_count }} 份</el-tag>
          <el-tag type="success">纠偏改善 {{ evalResult.improved_count }} 份</el-tag>
          <el-tag :type="evalResult.misjudgment_count ? 'danger' : 'success'">
            误判样例 {{ evalResult.misjudgment_count }} 份
          </el-tag>
        </div>
        <div v-if="Object.keys(evalResult.hit_by_type || {}).length" class="muted small mb8">
          命中分布：{{ Object.entries(evalResult.hit_by_type).map(([k, v]) => `${k} ${v}`).join(' · ') }}
        </div>
        <el-alert v-if="evalResult.misjudgment_count" type="error" :closable="false" class="mb8"
                  :title="`发现 ${evalResult.misjudgment_count} 份误判样例，请核对后再决定是否启用`" />
        <el-table v-if="evalResult.diffs?.length" :data="evalResult.diffs" size="small" max-height="340">
          <el-table-column prop="filename" label="样本文件" min-width="160" show-overflow-tooltip />
          <el-table-column label="原归档口径" width="120">
            <template #default="{ row }">{{ row.ground_truth.document_type || '—' }}</template>
          </el-table-column>
          <el-table-column label="改动前" width="140">
            <template #default="{ row }">{{ row.before.document_type }} ({{ Math.round(row.before.confidence * 100) }}%)</template>
          </el-table-column>
          <el-table-column label="改动后" width="140">
            <template #default="{ row }">{{ row.after.document_type }} ({{ Math.round(row.after.confidence * 100) }}%)</template>
          </el-table-column>
          <el-table-column label="评估" width="90">
            <template #default="{ row }">
              <el-tag v-if="row.is_misjudgment" size="small" type="danger">误判</el-tag>
              <el-tag v-else-if="row.is_improvement" size="small" type="success">改善</el-tag>
              <el-tag v-else size="small" type="info">变化</el-tag>
            </template>
          </el-table-column>
        </el-table>
        <el-empty v-else description="试算对现有历史已归档样本无结果改动（旧档案未被改写）" :image-size="50" />
      </template>
    </div>
    <template #footer>
      <el-button @click="evalDialog = false">关闭</el-button>
      <el-button v-if="evalTarget?.candidate_rule" type="primary" :disabled="evalLoading" @click="applyEvaluated">
        保存快照并启用
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.mb14 { margin-bottom: 14px; }
.head { display: flex; justify-content: space-between; align-items: center; font-weight: 650; }
.desc { font-size: 12.5px; color: var(--df-muted); line-height: 1.8; margin-bottom: 12px; }
.row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.file { font-size: 12px; color: var(--df-muted); }
.mt10 { margin-top: 10px; }
.mt8 { margin-top: 8px; }
.mr4 { margin-right: 4px; }
.mb8 { margin-bottom: 8px; }
.small { font-size: 12px; }
.muted { color: var(--df-muted); }
.lbl { font-size: 12px; font-weight: 650; color: var(--df-ink); margin-bottom: 6px; }
.tags { display: flex; flex-wrap: wrap; gap: 2px; max-height: 160px; overflow: auto; }
.ml6 { margin-left: 6px; }
code { font-size: 12px; padding: 0 4px; border-radius: 4px; background: var(--df-line); }
</style>
