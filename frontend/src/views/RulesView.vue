<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onActivated, onMounted, ref } from 'vue'
import http from '../api/client'
import { useRouter } from 'vue-router'
import { fmtTime } from '../utils/format'

const router = useRouter()

const tab = ref('categories')
const tree = ref<any[]>([])
const flatCats = ref<any[]>([])
const rules = ref<any[]>([])
const templates = ref<any[]>([])
const fnameRules = ref<any[]>([])
const fieldDefs = ref<any[]>([])
const fieldFilterType = ref('')
const fieldDialog = ref(false)
const fieldForm = ref<any>({
  document_type: '', name: '', aliasesText: '', field_type: 'text', unit: '',
  required_when: 'none', extract_mode: 'label', extract_pattern: '',
  valMin: null as number | null, valMax: null as number | null, valRegex: '',
  sort_order: 100, enabled: true,
})
const samples = ref<any[]>([])
const reqs = ref<any[]>([])
const reqDirty = ref(false)
const ruleDialog = ref(false)
const ruleForm = ref<any>({ name: '', pattern: '', match_type: 'keyword', field: 'any', category_id: null, document_type: '', confidence: 0.9, priority: 100, enabled: true })
const ruleEvalDialog = ref(false)
const ruleEvalLoading = ref(false)
const ruleEvalResult = ref<any>(null)
const sim = ref<any>({ filename: '', text: '', result: null })
const hist = ref<any>({ open: false, loading: false, result: null, limit: 200 })
const DECISION_CN: Record<string, string> = { auto: '自动归档', review: '人工审核', manual: '人工判断' }
async function runHistorySim() {
  hist.value.loading = true
  try {
    hist.value.result = await http.post('/rules/simulate-history', { limit: hist.value.limit })
    hist.value.open = true
  } finally { hist.value.loading = false }
}
const fnameDialog = ref(false)
const fnameForm = ref<any>({ name: '', kind: 'clean', regex: '', replacement: '', category_id: null, document_type: '', confidence: 0.99, priority: 100, enabled: true })

async function loadCats() {
  tree.value = await http.get('/categories/tree')
  flatCats.value = await http.get('/categories/flat')
}
async function loadRules() { rules.value = await http.get('/rules') }
async function loadTemplates() { templates.value = await http.get('/rules/templates/rename') }
async function loadFname() { fnameRules.value = await http.get('/rules/filename') }
async function loadFieldDefs() {
  const params: any = {}
  if (fieldFilterType.value !== '__ALL__') params.document_type = fieldFilterType.value
  fieldDefs.value = await http.get('/rules/fields', {
    params: fieldFilterType.value ? { document_type: fieldFilterType.value === '__GLOBAL__' ? '' : fieldFilterType.value } : {},
  })
}
async function loadSamples() { samples.value = await http.get('/review/samples') }
async function loadReqs() {
  reqs.value = await http.get('/bundles/requirements')
  reqDirty.value = false
}

async function addCat(parent: any) {
  const { value } = await ElMessageBox.prompt('分类名', parent ? `在「${parent.name}」下新增` : '新增一级分类')
  if (!value) return
  await http.post('/categories', { name: value, parent_id: parent?.id ?? null })
  await loadCats()
}
async function delCat(c: any) {
  await ElMessageBox.confirm(`删除分类「${c.name}」？`, '删除', { type: 'warning' })
  await http.delete(`/categories/${c.id}`)
  await loadCats()
}
async function editKeywords(c: any) {
  const cur: any = await http.get(`/categories/${c.id}/keywords`)
  const { value } = await ElMessageBox.prompt('逗号分隔', `「${c.name}」关键词`, { inputValue: cur.join(', '), inputType: 'textarea' })
  if (value === null) return
  await http.put(`/categories/${c.id}/keywords`, { keywords: value.split(/[,，]/).map((s: string) => s.trim()).filter(Boolean) })
  ElMessage.success('已保存')
}

function newRule() { ruleForm.value = { name: '', pattern: '', match_type: 'keyword', field: 'any', category_id: null, document_type: '', confidence: 0.9, priority: 100, enabled: true }; ruleDialog.value = true }
async function saveRule() {
  if (ruleForm.value.id) await http.put(`/rules/${ruleForm.value.id}`, ruleForm.value)
  else await http.post('/rules', ruleForm.value)
  ruleDialog.value = false
  await loadRules()
}
async function delRule(r: any) { await http.delete(`/rules/${r.id}`); await loadRules() }
async function toggleRule(r: any) { await http.put(`/rules/${r.id}`, { ...r }); await loadRules() }

async function evaluateRuleRow(r: any) {
  ruleEvalResult.value = null
  ruleEvalDialog.value = true
  ruleEvalLoading.value = true
  try {
    ruleEvalResult.value = await http.post('/memory/evaluate', {
      rule_id: r.id,
      action: r.enabled ? 'disable' : 'enable',
    })
  } finally {
    ruleEvalLoading.value = false
  }
}

async function evaluateRuleDraft() {
  ruleEvalResult.value = null
  ruleEvalDialog.value = true
  ruleEvalLoading.value = true
  try {
    const f = ruleForm.value
    ruleEvalResult.value = await http.post('/memory/evaluate', {
      rule_id: f.id || null,
      candidate_rule: {
        name: f.name, pattern: f.pattern, match_type: f.match_type, field: f.field,
        category_id: f.category_id, document_type: f.document_type || '',
        confidence: f.confidence, priority: f.priority, enabled: true,
      },
      action: f.id ? 'update' : 'test',
    })
  } finally {
    ruleEvalLoading.value = false
  }
}

async function addTemplate() {
  const { value } = await ElMessageBox.prompt(
    '占位符：{date} {contract_no} {amount} {company} {counterparty} {title} {type} {category} {year} {month}；分隔符直接写 _ 或 -',
    '新增重命名模板', { inputPlaceholder: '如：发票_{date}_{amount}元' })
  if (!value) return
  const picked = await ElMessageBox.prompt(
    '这条模板适用于哪个单据类型？通用默认改名规则请在「系统设置 → 目录与归档」里改，改完立刻生效。',
    '新增重命名模板', { inputPlaceholder: '如：发票 / 银行回单', inputValue: '', confirmButtonText: '保存' })
    .then((r) => String(r.value || '').trim()).catch(() => null)
  if (picked === null) return
  if (!picked) ElMessage.warning('没有适用类型的模板不会自动生效，只能在审核页手动选中')
  await http.post('/rules/templates/rename', { name: value.slice(0, 12), pattern: value, document_type: picked, is_default: false })
  await loadTemplates()
}
async function delTemplate(t: any) { await http.delete(`/rules/templates/rename/${t.id}`); await loadTemplates() }

function newFname() {
  fnameForm.value = { name: '', kind: 'clean', regex: '', replacement: '', category_id: null, document_type: '', confidence: 0.99, priority: 100, enabled: true }
  fnameDialog.value = true
}
function editFname(r: any) {
  fnameForm.value = {
    id: r.id, name: r.name, kind: r.kind || 'clean', regex: r.regex, replacement: r.replacement || '',
    category_id: r.category_id ?? null, document_type: r.document_type || '',
    confidence: r.confidence ?? 0.99, priority: r.priority ?? 100, enabled: !!r.enabled,
  }
  fnameDialog.value = true
}
async function saveFname() {
  const f = fnameForm.value
  if (!f.name?.trim() || !f.regex?.trim()) { ElMessage.warning('名称与匹配式不能为空'); return }
  if (f.kind === 'direct' && !f.document_type?.trim() && !f.category_id) {
    ElMessage.warning('直达规则需要指定单据类型或目标分类'); return
  }
  const body: any = {
    name: f.name.trim(), kind: f.kind, regex: f.regex, replacement: f.kind === 'direct' ? '' : (f.replacement || ''),
    category_id: f.category_id ?? null, document_type: f.document_type || '',
    confidence: f.kind === 'direct' ? f.confidence : null, priority: f.priority ?? 100, enabled: !!f.enabled,
  }
  if (f.id) await http.put(`/rules/filename/${f.id}`, body)
  else await http.post('/rules/filename', body)
  fnameDialog.value = false
  await loadFname()
}
async function delFname(r: any) { await http.delete(`/rules/filename/${r.id}`); await loadFname() }
async function toggleFname(r: any) {
  await http.put(`/rules/filename/${r.id}`, {
    name: r.name, kind: r.kind || 'clean', regex: r.regex, replacement: r.replacement || '',
    category_id: r.category_id ?? null, document_type: r.document_type || '',
    confidence: r.confidence ?? null, priority: r.priority ?? 100, enabled: !r.enabled,
  })
  await loadFname()
}

async function runSim() {
  sim.value.result = await http.post('/rules/simulate', { filename: sim.value.filename, text: sim.value.text })
}

const countCats = computed(() => flatCats.value.length)
function refreshAll() { loadCats(); loadRules(); loadTemplates(); loadFname(); loadFieldDefs(); loadSamples(); loadReqs() }
const DOC_TYPE_OPTIONS = ['销售合同', '采购合同', '合同', '发票', '结算单', '提货单', '出货单', '入库单', '银行回单']
const FIELD_TYPE_LABEL: Record<string, string> = {
  text: '文本', number: '数字', quantity: '数量', money: '金额', date: '日期', identifier: '编号',
}
const REQ_LABEL: Record<string, string> = {
  none: '选填', always: '始终必填', on_archive: '归档前必填', when_unit_price: '有单价时必填',
}
const MODE_LABEL: Record<string, string> = {
  builtin: '内置+别名', label: '按标签提取', regex: '正则提取', manual: '仅人工填写',
}

function newFieldDef() {
  fieldForm.value = {
    document_type: fieldFilterType.value === '__GLOBAL__' ? '' : fieldFilterType.value,
    name: '', aliasesText: '', field_type: 'text', unit: '',
    required_when: 'none', extract_mode: 'label', extract_pattern: '',
    valMin: null, valMax: null, valRegex: '', sort_order: 100, enabled: true,
  }
  fieldDialog.value = true
}

function editFieldDef(row: any) {
  const vr = row.validation_rule || {}
  fieldForm.value = {
    id: row.id,
    document_type: row.document_type || '',
    name: row.name,
    aliasesText: (row.aliases || []).join('，'),
    field_type: row.field_type || 'text',
    unit: row.unit || '',
    required_when: row.required_when || 'none',
    extract_mode: row.extract_mode || 'label',
    extract_pattern: row.extract_pattern || '',
    valMin: vr.min ?? null,
    valMax: vr.max ?? null,
    valRegex: vr.regex || '',
    sort_order: row.sort_order ?? 100,
    enabled: row.enabled !== false,
  }
  fieldDialog.value = true
}

async function saveFieldDef() {
  const f = fieldForm.value
  const vrule: any = {}
  if (f.valMin !== null && f.valMin !== '' && !Number.isNaN(Number(f.valMin))) vrule.min = Number(f.valMin)
  if (f.valMax !== null && f.valMax !== '' && !Number.isNaN(Number(f.valMax))) vrule.max = Number(f.valMax)
  if (f.valRegex && f.valRegex.trim()) vrule.regex = f.valRegex.trim()
  if (f.name === '数量') { vrule.check_qty_price_total = true; vrule.tolerance_pct = 1.0 }
  const payload = {
    document_type: (f.document_type || '').trim(),
    name: (f.name || '').trim(),
    aliases: String(f.aliasesText || '').split(/[,，、;；]/).map((s: string) => s.trim()).filter(Boolean),
    field_type: f.field_type,
    unit: (f.unit || '').trim(),
    required_when: f.required_when,
    extract_mode: f.extract_mode,
    extract_pattern: (f.extract_pattern || '').trim(),
    validation_rule: vrule,
    sort_order: Number(f.sort_order || 100),
    enabled: !!f.enabled,
  }
  if (f.id) await http.put(`/rules/fields/${f.id}`, payload)
  else await http.post('/rules/fields', payload)
  fieldDialog.value = false
  ElMessage.success('字段配置已保存')
  await loadFieldDefs()
}

async function toggleFieldDef(row: any) {
  await http.put(`/rules/fields/${row.id}`, {
    document_type: row.document_type || '', name: row.name, aliases: row.aliases || [],
    field_type: row.field_type, unit: row.unit || '', required_when: row.required_when,
    extract_mode: row.extract_mode, extract_pattern: row.extract_pattern || '',
    validation_rule: row.validation_rule || {}, sort_order: row.sort_order ?? 100, enabled: row.enabled,
  })
  await loadFieldDefs()
}

async function delFieldDef(row: any) {
  await ElMessageBox.confirm(`删除字段配置「${row.name}」？`, '删除字段配置', { type: 'warning' })
  await http.delete(`/rules/fields/${row.id}`)
  await loadFieldDefs()
}
const CONTRACT_ROLES = ['销售合同', '采购合同', '框架合同', '补充协议']
const REQUIRED_ROLES = ['发票', '结算单', '提货单', '入库单', '出货单', '银行回单']

function markDirty() { reqDirty.value = true }
function addReq() {
  reqs.value.push({ contract_role: '销售合同', required_role: '发票', min_count: 1,
    amount_check: true, enabled: true })
  markDirty()
}
function delReq(row: any) { reqs.value = reqs.value.filter((x) => x !== row); markDirty() }

async function saveReqs() {
  if (reqs.value.some((x) => !x.contract_role || !x.required_role)) {
    ElMessage.warning('合同类型与必备单据都不能留空'); return
  }
  const dup = new Set(reqs.value.map((x) => x.contract_role + '|' + x.required_role))
  if (dup.size !== reqs.value.length) { ElMessage.warning('同一种合同的同一种单据不要重复配置'); return }
  await http.put('/bundles/requirements', reqs.value.map((x) => ({
    contract_role: x.contract_role, required_role: x.required_role, min_count: x.min_count,
    amount_check: x.amount_check, enabled: x.enabled,
  })))
  reqDirty.value = false
  ElMessage.success('已保存，下次对账与归集按新清单计算')
}

onMounted(refreshAll)
onActivated(refreshAll)
</script>

<template>
  <el-card>
    <el-tabs v-model="tab">
      <el-tab-pane :label="`分类与关键词 (${countCats})`" name="categories">
        <el-button size="small" @click="addCat(null)">新增一级分类</el-button>
        <el-tree-node-content>
          <el-tree :data="tree" node-key="id" default-expand-all style="margin-top: 10px">
            <template #default="{ data }">
              <span class="cat-row">
                <span>{{ data.name }}<small class="muted" style="margin-left: 6px">{{ data.doc_count ? `已归档 ${data.doc_count}` : '' }}</small></span>
                <span>
                  <el-button size="small" text @click.stop="editKeywords(data)">关键词</el-button>
                  <el-button size="small" text @click.stop="addCat(data)">子分类</el-button>
                  <el-button size="small" text type="danger" @click.stop="delCat(data)">删</el-button>
                </span>
              </span>
            </template>
          </el-tree>
        </el-tree-node-content>
      </el-tab-pane>

      <el-tab-pane label="识别规则" name="rules">
        <el-button size="small" type="primary" @click="newRule">新增规则</el-button>
        <el-table :data="rules" size="small" style="margin-top: 10px">
          <el-table-column prop="name" label="名称" width="160" />
          <el-table-column prop="pattern" label="模式" width="160" show-overflow-tooltip />
          <el-table-column prop="match_type" label="方式" width="80" />
          <el-table-column prop="field" label="作用域" width="80" />
          <el-table-column prop="document_type" label="判为类型" width="110" />
          <el-table-column label="分类" width="150">
            <template #default="{ row }">{{ flatCats.find(c => c.id === row.category_id)?.path || '-' }}</template>
          </el-table-column>
          <el-table-column prop="confidence" label="置信" width="70" />
          <el-table-column prop="priority" label="优先级" width="70" />
          <el-table-column label="启用" width="70">
            <template #default="{ row }"><el-switch :model-value="row.enabled" size="small" @change="toggleRule(row)" /></template>
          </el-table-column>
          <el-table-column label="操作" width="160">
            <template #default="{ row }">
              <el-button size="small" text type="primary" @click="evaluateRuleRow(row)">试算</el-button>
              <el-button size="small" text @click="ruleForm = { ...row }; ruleDialog = true">编辑</el-button>
              <el-button size="small" text type="danger" @click="delRule(row)">删</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="重命名模板" name="templates">
        <div class="hint" style="margin-bottom: 8px">
          这里只放「按单据类型定制」的模板（如发票、银行回单）；通用默认的重命名规则在「系统设置 → 目录与归档」里改，
          那里改完立刻生效。适用类型留空的模板不会被自动选中。
        </div>
        <el-button size="small" @click="addTemplate">新增模板</el-button>
        <el-table :data="templates" size="small" style="margin-top: 10px">
          <el-table-column prop="name" label="名称" width="140" />
          <el-table-column prop="pattern" label="模板" show-overflow-tooltip />
          <el-table-column prop="document_type" label="适用类型" width="140" />
          <el-table-column label="默认" width="80">
            <template #default="{ row }"><el-tag v-if="row.is_default" size="small">默认</el-tag></template>
          </el-table-column>
          <el-table-column width="70">
            <template #default="{ row }"><el-button size="small" text type="danger" @click="delTemplate(row)">删</el-button></template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="文件名规则" name="fname">
        <div class="hint muted" style="margin-bottom: 8px">
          <b>清洗规则</b>：入库识别前对文件名主体做正则替换（如去「副本」「(1)」）；<b>直达规则</b>：文件名命中（忽略大小写）即直接判为指定单据类型/分类并跳过 OCR 与 AI，置信度默认 0.99。两类规则按优先级从小到大依次判断。
        </div>
        <el-button size="small" type="primary" @click="newFname">新增规则</el-button>
        <el-table :data="fnameRules" size="small" style="margin-top: 10px">
          <el-table-column label="类型" width="86">
            <template #default="{ row }">
              <el-tag size="small" :type="row.kind === 'direct' ? 'success' : 'info'">{{ row.kind === 'direct' ? '直达' : '清洗' }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="name" label="名称" width="170" show-overflow-tooltip />
          <el-table-column prop="regex" label="匹配正则" min-width="140" show-overflow-tooltip />
          <el-table-column label="替换为 / 判定为" min-width="170" show-overflow-tooltip>
            <template #default="{ row }">
              <template v-if="row.kind === 'direct'">
                {{ row.document_type || '-' }} → {{ flatCats.find(c => c.id === row.category_id)?.path || '按类型自动归类' }}
                <span class="muted">（{{ row.confidence ?? 0.99 }}）</span>
              </template>
              <template v-else>{{ row.replacement === '' ? '（删除）' : row.replacement }}</template>
            </template>
          </el-table-column>
          <el-table-column prop="priority" label="优先级" width="70" />
          <el-table-column label="启用" width="64">
            <template #default="{ row }"><el-switch :model-value="row.enabled" size="small" @change="toggleFname(row)" /></template>
          </el-table-column>
          <el-table-column width="104">
            <template #default="{ row }">
              <el-button size="small" text @click="editFname(row)">编辑</el-button>
              <el-button size="small" text type="danger" @click="delFname(row)">删</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="字段配置" name="fields">
        <div class="hint" style="margin-bottom: 8px">
          按单据类型定义字段别名、单位、必填条件、提取方式与校验规则。留空类型表示「通用默认」，可按具体单据类型覆盖；缺必填项或「数量 × 单价 ≠ 金额」时自动转人工审核。
        </div>
        <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 10px">
          <el-select v-model="fieldFilterType" clearable placeholder="全部单据类型" style="width: 180px" @change="loadFieldDefs">
            <el-option label="通用默认" value="__GLOBAL__" />
            <el-option v-for="t in DOC_TYPE_OPTIONS" :key="t" :label="t" :value="t" />
          </el-select>
          <el-button size="small" type="primary" @click="newFieldDef">新增字段配置</el-button>
        </div>
        <el-table :data="fieldDefs" size="small">
          <el-table-column label="适用单据" width="110">
            <template #default="{ row }">
              <el-tag size="small" :type="row.document_type ? 'primary' : 'info'">{{ row.document_type || '通用' }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="name" label="字段名" width="100" />
          <el-table-column label="别名" min-width="160" show-overflow-tooltip>
            <template #default="{ row }">{{ (row.aliases || []).join('、') || '—' }}</template>
          </el-table-column>
          <el-table-column label="类型" width="76">
            <template #default="{ row }">{{ FIELD_TYPE_LABEL[row.field_type] || row.field_type }}</template>
          </el-table-column>
          <el-table-column prop="unit" label="单位" width="70" />
          <el-table-column label="必填" width="105">
            <template #default="{ row }">
              <el-tag size="small" :type="row.required_when === 'none' ? 'info' : 'warning'">
                {{ REQ_LABEL[row.required_when] || row.required_when }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="提取方式" width="100">
            <template #default="{ row }">{{ MODE_LABEL[row.extract_mode] || row.extract_mode }}</template>
          </el-table-column>
          <el-table-column label="启用" width="70">
            <template #default="{ row }"><el-switch v-model="row.enabled" size="small" @change="toggleFieldDef(row)" /></template>
          </el-table-column>
          <el-table-column label="操作" width="110">
            <template #default="{ row }">
              <el-button size="small" text @click="editFieldDef(row)">编辑</el-button>
              <el-button size="small" text type="danger" @click="delFieldDef(row)">删</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane :label="`样例库 (${samples.length})`" name="samples">
        <div style="font-size: 12px; color: var(--el-text-color-secondary); margin-bottom: 8px">
          审核确认时勾选“存为样例”，同模板文档下次零成本直接命中。
        </div>
        <el-table :data="samples" size="small">
          <el-table-column prop="name" label="样例" />
          <el-table-column prop="document_type" label="类型" width="140" />
          <el-table-column label="时间" width="160">
            <template #default="{ row }"><span class="mono muted">{{ fmtTime(row.created_at) }}</span></template>
          </el-table-column>
          <el-table-column width="70">
            <template #default="{ row }"><el-button size="small" text type="danger" @click="http.delete(`/review/samples/${row.id}`).then(loadSamples)">删</el-button></template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="归集与必备单据" name="bundles">
        <div class="hint muted" style="margin-bottom: 10px">
          每类合同需要哪些随附单据，直接决定文档归集的齐备度和对账里的「缺发票 / 缺提货单」差异。
          回款凭证不在这里配置（由「未回款」检查负责），避免同一件事报两条。
        </div>
        <el-button size="small" type="primary" @click="addReq">新增一条</el-button>
        <el-button size="small" @click="saveReqs" :disabled="!reqDirty">保存清单</el-button>
        <el-tag v-if="reqDirty" size="small" type="warning" style="margin-left: 8px">有未保存的修改</el-tag>
        <el-table :data="reqs" size="small" style="margin-top: 10px">
          <el-table-column label="合同类型" width="170">
            <template #default="{ row }">
              <el-select v-model="row.contract_role" size="small" filterable allow-create style="width: 150px"
                         @change="markDirty()">
                <el-option v-for="r in CONTRACT_ROLES" :key="r" :label="r" :value="r" />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column label="必备单据" width="170">
            <template #default="{ row }">
              <el-select v-model="row.required_role" size="small" filterable allow-create style="width: 150px"
                         @change="markDirty()">
                <el-option v-for="r in REQUIRED_ROLES" :key="r" :label="r" :value="r" />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column label="至少几份" width="110">
            <template #default="{ row }">
              <el-input-number v-model="row.min_count" :min="1" :max="20" size="small" controls-position="right"
                               style="width: 88px" @change="markDirty()" />
            </template>
          </el-table-column>
          <el-table-column label="核对金额" width="100">
            <template #default="{ row }"><el-switch v-model="row.amount_check" size="small" @change="markDirty()" /></template>
          </el-table-column>
          <el-table-column label="启用" width="80">
            <template #default="{ row }"><el-switch v-model="row.enabled" size="small" @change="markDirty()" /></template>
          </el-table-column>
          <el-table-column label="操作" width="80">
            <template #default="{ row }">
              <el-button size="small" text type="danger" @click="delReq(row)">删</el-button>
            </template>
          </el-table-column>
        </el-table>
        <div class="hint muted" style="margin-top: 10px">
          合同类型取自分类叶子名（销售合同 / 采购合同 / 框架合同 / 补充协议），也可以手写你自己的叶子名。
          采购↔销售包的合并建议在「文档归集」页处理，阈值在
          <el-button link type="primary" size="small" @click="router.push('/settings')">设置 → 归集</el-button>
          里调。
        </div>
      </el-tab-pane>

      <el-tab-pane label="规则模拟器" name="sim">
        <el-input v-model="sim.filename" placeholder="文件名" style="margin-bottom: 8px" />
        <el-input v-model="sim.text" type="textarea" :rows="6" placeholder="粘贴文档正文，测试规则命中与置信度" style="margin-bottom: 8px" />
        <el-button type="primary" @click="runSim">模拟识别</el-button>
        <el-button :loading="hist.loading" @click="runHistorySim">历史文档试算</el-button>
        <div class="sim-note">历史文档试算：用当前规则对最近的待审核 / 待整理 / 失败文档批量跑一遍（不调用 AI、不改动任何数据），看规则调整会影响多少结论。</div>
        <template v-if="sim.result">
          <el-alert v-if="sim.result.cleaned_filename && sim.result.cleaned_filename !== sim.filename" style="margin-top: 10px" type="info" :closable="false"
                    :title="`文件名清洗后：${sim.result.cleaned_filename}`" />
          <el-alert v-if="sim.result.direct_rule" style="margin-top: 8px" type="success" :closable="false"
                    :title="`命中文件名直达规则「${sim.result.direct_rule.name}」：跳过 OCR 与 AI`" />
          <el-alert style="margin-top: 10px" :closable="false" :type="(sim.result.field_issues || []).length ? 'warning' : 'success'">
            类型：<b>{{ sim.result.result.document_type }}</b> ·
            分类：{{ sim.result.result.category_path || '-' }} ·
            置信度：<b>{{ sim.result.result.confidence }}</b> → {{ sim.result.decision === 'auto_archive' ? '自动归档' : sim.result.decision === 'review' ? '人工审核' : '人工判断' }}
          </el-alert>
          <el-alert v-if="(sim.result.field_issues || []).length" style="margin-top: 8px" type="warning" :closable="false"
                    :title="'字段校验提示：' + sim.result.field_issues.map((x: any) => x.message).join('；')" />
          <el-descriptions :column="3" border size="small" style="margin-top: 8px">
            <el-descriptions-item v-for="(v, k) in sim.result.extracted" :key="k" :label="String(k)">
              {{ v[0] }} <span class="muted">({{ Math.round((v[1] || 0) * 100) }}%)</span>
            </el-descriptions-item>
          </el-descriptions>
          <el-descriptions :column="4" border size="small" style="margin-top: 8px">
            <el-descriptions-item v-for="(v, k) in sim.result.result.detail" :key="k" :label="String(k)">{{ v }}</el-descriptions-item>
          </el-descriptions>
          <el-table :data="sim.result.rule_hits" size="small" style="margin-top: 8px">
            <el-table-column prop="name" label="命中规则" />
            <el-table-column prop="document_type" label="判为" width="100" />
            <el-table-column label="依据" width="110">
              <template #default="{ row }">
                <el-tag size="small" :type="row.where === 'title' ? 'success' : 'info'">
                  {{ row.where === 'title' ? '标题命中' : '正文提及' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="confidence" label="基准" width="80" />
            <el-table-column prop="score" label="计分" width="80" />
          </el-table>
          <div class="sim-note">正文深处提到「发票/提货」只按 0.55 折算，压不过标题里的类型词。</div>
        </template>
      </el-tab-pane>
    </el-tabs>

    <el-dialog v-model="hist.open" title="历史文档试算结果" width="760px">
      <template v-if="hist.result">
        <el-alert :closable="false" type="info" style="margin-bottom: 10px"
                  :title="`共试算 ${hist.result.total} 份：自动归档 ${hist.result.by_decision.auto} · 人工审核 ${hist.result.by_decision.review} · 人工判断 ${hist.result.by_decision.manual}`" />
        <div class="hist-sec">命中规则分布</div>
        <el-table :data="hist.result.by_rule" size="small" empty-text="没有命中任何识别规则">
          <el-table-column prop="name" label="规则" />
          <el-table-column prop="count" label="命中份数" width="100" />
        </el-table>
        <div class="hist-sec">与当前类型不一致（最多列 20 条）</div>
        <el-table :data="hist.result.mismatches" size="small" empty-text="类型全部一致">
          <el-table-column prop="filename" label="文件" min-width="200" show-overflow-tooltip />
          <el-table-column prop="current_type" label="当前类型" width="120" />
          <el-table-column prop="sim_type" label="试算类型" width="120" />
          <el-table-column label="试算结论" width="100">
            <template #default="{ row }">{{ DECISION_CN[row.decision] || row.decision }}</template>
          </el-table-column>
        </el-table>
      </template>
    </el-dialog>

    <el-dialog v-model="fnameDialog" :title="fnameForm.id ? '编辑文件名规则' : '新增文件名规则'" width="540px">
      <el-form label-width="96px">
        <el-form-item label="规则类型">
          <el-radio-group v-model="fnameForm.kind">
            <el-radio value="clean">清洗（正则替换）</el-radio>
            <el-radio value="direct">直达（直接判类型/分类）</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="名称"><el-input v-model="fnameForm.name" placeholder="如：销售合同编码 或 去副本后缀" /></el-form-item>
        <el-form-item :label="fnameForm.kind === 'direct' ? '文件名匹配' : '匹配正则'">
          <el-input v-model="fnameForm.regex" :placeholder="fnameForm.kind === 'direct' ? '如：^SJWLXS 或 SJWLXS' : '如：副本|\\(\\d+\\)$'" />
          <div class="hint muted" style="margin-top: 4px">
            {{ fnameForm.kind === 'direct' ? '在文件名中搜索（忽略大小写），命中即直达，不解析不 OCR 不调 AI' : '对文件名主体（不含扩展名）做替换，替换为空表示删除匹配段' }}
          </div>
        </el-form-item>
        <template v-if="fnameForm.kind === 'direct'">
          <el-form-item label="判为类型">
            <el-select v-model="fnameForm.document_type" clearable filterable allow-create default-first-option placeholder="如：销售合同" style="width: 220px">
              <el-option v-for="t in DOC_TYPE_OPTIONS" :key="t" :label="t" :value="t" />
            </el-select>
          </el-form-item>
          <el-form-item label="归入分类">
            <el-select v-model="fnameForm.category_id" clearable filterable placeholder="留空则按类型自动归类" style="width: 280px">
              <el-option v-for="c in flatCats" :key="c.id" :label="c.path" :value="c.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="置信度"><el-slider v-model="fnameForm.confidence" :min="0.5" :max="1" :step="0.01" show-input /></el-form-item>
        </template>
        <el-form-item v-else label="替换为"><el-input v-model="fnameForm.replacement" placeholder="留空表示删除匹配到的部分" /></el-form-item>
        <el-form-item label="优先级"><el-input-number v-model="fnameForm.priority" :min="1" :max="999" /><span class="hint muted" style="margin-left: 8px">数字越小越先判断</span></el-form-item>
        <el-form-item label="启用"><el-switch v-model="fnameForm.enabled" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="fnameDialog = false">取消</el-button>
        <el-button type="primary" @click="saveFname">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="ruleDialog" :title="ruleForm.id ? '编辑规则' : '新增规则'" width="520px">
      <el-form label-width="90px">
        <el-form-item label="名称"><el-input v-model="ruleForm.name" /></el-form-item>
        <el-form-item label="模式"><el-input v-model="ruleForm.pattern" placeholder="关键词或正则" /></el-form-item>
        <el-form-item label="匹配方式">
          <el-radio-group v-model="ruleForm.match_type"><el-radio value="keyword">关键词</el-radio><el-radio value="regex">正则</el-radio></el-radio-group>
        </el-form-item>
        <el-form-item label="作用域">
          <el-select v-model="ruleForm.field" style="width: 160px">
            <el-option label="文件名+正文" value="any" /><el-option label="仅文件名" value="filename" /><el-option label="仅正文" value="text" />
          </el-select>
        </el-form-item>
        <el-form-item label="判为类型"><el-input v-model="ruleForm.document_type" placeholder="如：合同 / 发票" /></el-form-item>
        <el-form-item label="归入分类">
          <el-select v-model="ruleForm.category_id" clearable style="width: 240px">
            <el-option v-for="c in flatCats" :key="c.id" :label="c.path" :value="c.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="置信度"><el-slider v-model="ruleForm.confidence" :min="0" :max="1" :step="0.01" show-input /></el-form-item>
        <el-form-item label="优先级"><el-input-number v-model="ruleForm.priority" :min="1" /></el-form-item>
        <el-form-item label="启用"><el-switch v-model="ruleForm.enabled" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="evaluateRuleDraft">历史样本试算</el-button>
        <el-button @click="ruleDialog = false">取消</el-button>
        <el-button type="primary" @click="saveRule">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="ruleEvalDialog" title="规则历史样本试算" width="760px">
      <div v-loading="ruleEvalLoading">
        <template v-if="ruleEvalResult">
          <div style="display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 10px">
            <el-tag>样本 {{ ruleEvalResult.total_tested }} 份</el-tag>
            <el-tag type="info">命中 {{ ruleEvalResult.hit_count }} 份</el-tag>
            <el-tag type="warning">变化 {{ ruleEvalResult.changed_count }} 份</el-tag>
            <el-tag type="success">改善 {{ ruleEvalResult.improved_count }} 份</el-tag>
            <el-tag :type="ruleEvalResult.misjudgment_count ? 'danger' : 'success'">误判 {{ ruleEvalResult.misjudgment_count }} 份</el-tag>
          </div>
          <el-table v-if="ruleEvalResult.diffs?.length" :data="ruleEvalResult.diffs" size="small" max-height="320">
            <el-table-column prop="filename" label="样本文件" min-width="160" show-overflow-tooltip />
            <el-table-column label="原归档" width="110"><template #default="{ row }">{{ row.ground_truth.document_type || '—' }}</template></el-table-column>
            <el-table-column label="改动前" width="130"><template #default="{ row }">{{ row.before.document_type }} ({{ Math.round(row.before.confidence * 100) }}%)</template></el-table-column>
            <el-table-column label="改动后" width="130"><template #default="{ row }">{{ row.after.document_type }} ({{ Math.round(row.after.confidence * 100) }}%)</template></el-table-column>
            <el-table-column label="评估" width="80">
              <template #default="{ row }">
                <el-tag v-if="row.is_misjudgment" size="small" type="danger">误判</el-tag>
                <el-tag v-else-if="row.is_improvement" size="small" type="success">改善</el-tag>
                <el-tag v-else size="small" type="info">变化</el-tag>
              </template>
            </el-table-column>
          </el-table>
          <el-empty v-else description="对当前历史已归档样本无结果改动" :image-size="50" />
        </template>
      </div>
    </el-dialog>

    <el-dialog v-model="fieldDialog" :title="fieldForm.id ? '编辑字段配置' : '新增字段配置'" width="560px">
      <el-form label-width="96px" size="small">
        <el-form-item label="单据类型">
          <el-select v-model="fieldForm.document_type" filterable allow-create clearable placeholder="留空 = 通用默认" style="width: 100%">
            <el-option v-for="t in DOC_TYPE_OPTIONS" :key="t" :label="t" :value="t" />
          </el-select>
        </el-form-item>
        <el-form-item label="字段名称"><el-input v-model="fieldForm.name" placeholder="如：船名 / 货名 / 数量 / 航次" /></el-form-item>
        <el-form-item label="别名（逗号分）"><el-input v-model="fieldForm.aliasesText" placeholder="同义写法，如：船舶名称，轮船，Vessel" /></el-form-item>
        <el-form-item label="字段类型">
          <el-select v-model="fieldForm.field_type" style="width: 180px">
            <el-option v-for="(lbl, k) in FIELD_TYPE_LABEL" :key="k" :label="lbl" :value="k" />
          </el-select>
        </el-form-item>
        <el-form-item label="默认单位"><el-input v-model="fieldForm.unit" placeholder="如：吨 / 湿吨 / 元" style="width: 180px" /></el-form-item>
        <el-form-item label="必填条件">
          <el-select v-model="fieldForm.required_when" style="width: 180px">
            <el-option v-for="(lbl, k) in REQ_LABEL" :key="k" :label="lbl" :value="k" />
          </el-select>
        </el-form-item>
        <el-form-item label="提取方式">
          <el-select v-model="fieldForm.extract_mode" style="width: 180px">
            <el-option v-for="(lbl, k) in MODE_LABEL" :key="k" :label="lbl" :value="k" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="fieldForm.extract_mode === 'regex'" label="提取正则">
          <el-input v-model="fieldForm.extract_pattern" placeholder="如：航次[：:\s]*([A-Za-z0-9-]+)" />
        </el-form-item>
        <el-form-item label="数值范围">
          <div style="display: flex; gap: 8px; align-items: center">
            <el-input v-model="fieldForm.valMin" placeholder="最小值" style="width: 100px" />
            <span>~</span>
            <el-input v-model="fieldForm.valMax" placeholder="最大值" style="width: 100px" />
          </div>
        </el-form-item>
        <el-form-item label="校验正则"><el-input v-model="fieldForm.valRegex" placeholder="可选，匹配才算合规" /></el-form-item>
        <el-form-item label="排序 / 启用">
          <div style="display: flex; gap: 14px; align-items: center">
            <el-input-number v-model="fieldForm.sort_order" :min="1" :max="999" />
            <el-switch v-model="fieldForm.enabled" />
          </div>
        </el-form-item>
      </el-form>
      <template #footer><el-button @click="fieldDialog = false">取消</el-button><el-button type="primary" @click="saveFieldDef">保存</el-button></template>
    </el-dialog>
  </el-card>
</template>

<style scoped>
.cat-row { display: flex; justify-content: space-between; align-items: center; width: 100%; padding-right: 8px; }
.sim-note { margin-top: 6px; font-size: 12px; color: var(--df-muted); }
.hist-sec { margin: 12px 0 6px; font-size: 13px; font-weight: 600; }
</style>