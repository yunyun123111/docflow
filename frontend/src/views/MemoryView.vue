<script setup lang="ts">
import { Upload } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onActivated, onMounted, ref } from 'vue'
import http from '../api/client'
import { fmtTime } from '../utils/format'

const samples = ref<any[]>([])
const templates = ref<any[]>([])
const cats = ref<any[]>([])
const sampleLoading = ref(false)
const tplLoading = ref(false)
const learning = ref(false)
const backfilling = ref(false)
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

function refreshAll() { loadCats(); loadSamples(); loadTemplates() }
onMounted(refreshAll)
onActivated(refreshAll)
</script>

<template>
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
</style>
