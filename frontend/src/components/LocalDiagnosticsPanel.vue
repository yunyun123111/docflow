<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { clearDiagnostics, readDiagnostics, type DiagnosticEntry } from '../utils/diagnostics'

const entries = ref<DiagnosticEntry[]>([])
const refresh = () => { entries.value = readDiagnostics() }
const failures = computed(() => entries.value.filter((x) => x.message || (x.status && x.status >= 400)).length)
const apiEntries = computed(() => entries.value.filter((x) => x.kind === 'api' && x.duration_ms !== undefined))
const avgMs = computed(() => apiEntries.value.length
  ? Math.round(apiEntries.value.reduce((sum, x) => sum + (x.duration_ms || 0), 0) / apiEntries.value.length) : 0)

async function clear() {
  await ElMessageBox.confirm('清除保存在本机浏览器中的前端错误和 API 耗时记录？', '清除诊断记录', { type: 'warning' })
  clearDiagnostics()
  refresh()
  ElMessage.success('本机诊断记录已清除')
}

onMounted(refresh)
</script>

<template>
  <el-card shadow="never">
    <template #header>
      <div class="row-between">
        <span>本机前端诊断</span>
        <div class="row">
          <el-button size="small" @click="refresh">刷新</el-button>
          <el-button size="small" type="danger" plain :disabled="!entries.length" @click="clear">清除记录</el-button>
        </div>
      </div>
    </template>
    <div class="row mb8">
      <el-tag type="info">本机记录 {{ entries.length }} / 200</el-tag>
      <el-tag type="danger">错误 {{ failures }}</el-tag>
      <el-tag>API 平均 {{ avgMs }} ms</el-tag>
    </div>
    <el-alert :closable="false" type="info" title="错误与 API 耗时只保存在当前设备，不会发送到远程服务。" />
    <el-table :data="entries.slice(0, 80)" size="small" max-height="360" empty-text="暂无诊断记录" style="margin-top: 10px">
      <el-table-column label="时间" width="175">
        <template #default="{ row }">{{ new Date(row.at).toLocaleString() }}</template>
      </el-table-column>
      <el-table-column label="类型" width="85">
        <template #default="{ row }">{{ row.kind === 'api' ? 'API' : '前端错误' }}</template>
      </el-table-column>
      <el-table-column prop="name" label="请求 / 位置" min-width="220" show-overflow-tooltip />
      <el-table-column label="状态 / 耗时" width="120">
        <template #default="{ row }">{{ row.status ?? '—' }} · {{ row.duration_ms ?? '—' }} ms</template>
      </el-table-column>
      <el-table-column prop="message" label="错误详情" min-width="220" show-overflow-tooltip />
    </el-table>
  </el-card>
</template>
