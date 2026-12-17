<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import http from '../api/client'
import { fmtTime } from '../utils/format'
import DocPreview from './DocPreview.vue'

const emit = defineEmits<{ (e: 'changed'): void }>()
const data = ref<any>({ exact: [], suggestions: [], linked: [], history: [], unreadable: [] })
const loading = ref(false)
const saving = ref(false)
const tab = ref('exact')
const active = ref<any>(null)
const primary = ref<number | null>(null)
const left = ref<number | null>(null)
const right = ref<number | null>(null)
const groups = computed(() => data.value[tab.value] || [])
const labels: Record<string, string> = {
  archived: '已归档', need_review: '待审核', duplicate: '副本或关联版本', pending: '待整理', failed: '失败', recycled: '回收站',
}

async function load() {
  loading.value = true
  try {
    data.value = await http.get('/duplicates')
    active.value = null
    if (groups.value.length) select(groups.value[0])
  } finally { loading.value = false }
}

function select(group: any) {
  active.value = group
  primary.value = group.primary_id || group.items.find((d: any) => d.status === 'archived')?.id || group.items[0].id
  left.value = group.items[0]?.id || null
  right.value = group.items[1]?.id || null
}

function changeTab() {
  active.value = null
  if (groups.value.length) select(groups.value[0])
}

async function choose() {
  const group = active.value
  if (!group || !primary.value) return
  const kind = group.sha256 || group.items.every((d: any) => d.sha256 && d.sha256 === group.items[0].sha256) ? 'exact' : 'version'
  const selected = group.items.find((d: any) => d.id === primary.value)
  await ElMessageBox.confirm(
    `以「${selected.filename}」为主件，保留这组全部原文件。其余文件关联到主件，业务金额仅计主件。` +
    (selected.status === 'duplicate' && selected.previous_status !== 'archived' ? '该文件需要进入人工审核后才能计入业务。' : '') +
    (kind === 'version' ? '请确认这些文件属于同一份单据的不同版本。' : ''),
    kind === 'version' ? '确认版本关联' : '确认重复件主件',
    { confirmButtonText: '确认并保留全部文件', type: 'warning' },
  )
  saving.value = true
  try {
    await http.post('/duplicates/primary', {
      primary_id: primary.value, kind,
      hashes: Object.fromEntries(group.items.map((d: any) => [d.id, d.sha256])),
    })
    ElMessage.success('已保存主件与关联，全部原文件已保留')
    emit('changed')
    await load()
  } finally { saving.value = false }
}

async function undo(op: any) {
  await ElMessageBox.confirm('恢复这次处理前的文档状态和关联？', '撤回重复件或版本处理')
  saving.value = true
  try {
    await http.post(`/duplicates/undo/${op.id}`)
    ElMessage.success('已恢复处理前状态')
    emit('changed')
    await load()
  } finally { saving.value = false }
}

onMounted(load)
</script>

<template>
  <div v-loading="loading" class="duplicates">
    <div class="scan-bar">
      <span>已扫描 {{ data.scanned || 0 }} 份文档</span>
      <el-button :loading="loading" :disabled="saving" @click="load">重新扫描</el-button>
    </div>
    <el-alert v-if="data.unreadable.length" type="warning" :closable="false" show-icon
              :title="`${data.unreadable.length} 份文件缺失或无法读取，请核对后重新扫描`">
      <div v-for="doc in data.unreadable" :key="doc.id">#{{ doc.id }} {{ doc.filename }} · {{ doc.reason }}</div>
    </el-alert>
    <el-alert v-if="data.suggestions_truncated" type="info" :closable="false"
              title="疑似件本次最多显示 100 组并限制比较次数，处理后可重新扫描。" />
    <el-tabs v-model="tab" @tab-change="changeTab">
      <el-tab-pane :label="`完全相同（${data.exact.length}）`" name="exact" />
      <el-tab-pane :label="`疑似扫描件与修订版（${data.suggestions.length}）`" name="suggestions" />
      <el-tab-pane :label="`已关联（${data.linked.length}）`" name="linked" />
      <el-tab-pane label="处理记录" name="history" />
    </el-tabs>
    <el-table v-if="tab === 'history'" :data="data.history">
      <el-table-column label="时间" min-width="160"><template #default="{ row }">{{ fmtTime(row.created_at, true) }}</template></el-table-column>
      <el-table-column prop="primary_id" label="主件编号" width="100" />
      <el-table-column label="状态" width="100"><template #default="{ row }">{{ row.undone ? '已撤回' : '已处理' }}</template></el-table-column>
      <el-table-column label="操作"><template #default="{ row }"><el-button :disabled="row.undone || saving" @click="undo(row)">恢复处理前状态</el-button></template></el-table-column>
    </el-table>
    <template v-else>
      <div v-if="groups.length" class="group-list">
        <el-button v-for="(group, index) in groups" :key="index" :type="active === group ? 'primary' : 'default'"
                   :disabled="saving" @click="select(group)">
          {{ group.items[0].filename }} · {{ group.items.length }} 份
        </el-button>
      </div>
      <el-empty v-else :description="tab === 'exact' ? '未发现内容完全相同的文件' : tab === 'linked' ? '暂无已关联文件' : '未发现疑似扫描件或修订版'" />
      <template v-if="active">
        <p v-if="active.reason" class="muted">{{ active.reason }}，可并排核对后确认版本关系。</p>
        <el-table :data="active.items" size="small">
          <el-table-column label="主件" width="76"><template #default="{ row }"><el-radio v-model="primary" :value="row.id" :disabled="saving || row.file_exists === false"><span class="sr-only">选择 #{{ row.id }}</span></el-radio></template></el-table-column>
          <el-table-column label="文件" min-width="220"><template #default="{ row }"><div>#{{ row.id }} {{ row.filename }}</div><div class="file-path">{{ row.path }}</div></template></el-table-column>
          <el-table-column label="状态" min-width="105"><template #default="{ row }">{{ labels[row.status] || row.status }}</template></el-table-column>
          <el-table-column label="盖章" width="80"><template #default="{ row }">{{ row.has_seal === true ? '已检测到' : row.has_seal === false ? '未检测到' : '未检测' }}</template></el-table-column>
          <el-table-column label="关键字段" min-width="180"><template #default="{ row }"><div v-for="name in ['合同编号', '对方单位', '日期', '金额']" :key="name"><span v-if="row.fields[name]">{{ name }} {{ row.fields[name] }}</span></div></template></el-table-column>
        </el-table>
        <div class="choose-bar"><el-button type="primary" :loading="saving" :disabled="!primary || active.items.some((d: any) => d.file_exists === false)" @click="choose">设为主件并保留全部文件</el-button></div>
        <div class="comparison">
          <div v-for="side in ['left', 'right']" :key="side" class="preview-pane">
            <el-select :model-value="side === 'left' ? left : right" @update:model-value="(value: number) => side === 'left' ? left = value : right = value">
              <el-option v-for="doc in active.items" :key="doc.id" :value="doc.id" :label="`#${doc.id} ${doc.filename}`" />
            </el-select>
            <DocPreview :doc-id="side === 'left' ? left : right" pane height="560px" @fields-changed="emit('changed')" />
          </div>
        </div>
      </template>
    </template>
  </div>
</template>

<style scoped>
.scan-bar, .choose-bar { display: flex; align-items: center; gap: 16px; margin-bottom: 14px; }
.scan-bar { justify-content: space-between; }
.choose-bar { margin-top: 14px; }
.group-list { display: flex; gap: 8px; overflow-x: auto; padding-bottom: 16px; }
.group-list .el-button { margin-left: 0; max-width: 360px; flex-shrink: 0; overflow: hidden; }
.file-path { font-size: 11px; color: var(--el-text-color-secondary); word-break: break-all; }
.comparison { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
.preview-pane { min-width: 0; border: 1px solid var(--el-border-color); border-radius: 6px; overflow: hidden; }
.preview-pane > .el-select { width: 100%; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
@media (max-width: 850px) { .comparison { grid-template-columns: minmax(0, 1fr); } }
</style>
