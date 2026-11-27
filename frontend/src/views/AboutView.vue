<script setup lang="ts">
/**
 * 关于与授权：作者署名、许可证原文与本机安装指纹的集中展示位。
 *
 * 页面背景带一层极淡斜向水印（非商业使用 · 指纹前 8 位），
 * 截图或录屏即可留存授权指纹，作为纠纷举证依据；工作区页面不加水印。
 */
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import BrandLogo from '../components/BrandLogo.vue'
import http from '../api/client'

const brand = ref<any>(null)
const license = ref<any>(null)
const loading = ref(false)
const tab = ref('zh')

async function load() {
  loading.value = true
  try {
    const [b, l] = await Promise.all([http.get('/system/brand'), http.get('/system/license')])
    brand.value = b
    license.value = l
  } finally {
    loading.value = false
  }
}

const fpShort = computed(() => (brand.value?.fingerprint ?? '').replace(/^[A-Z]+-?/, '').replace('-', ''))

const watermark = computed(() => {
  if (!brand.value) return {}
  const text = `非商业使用 · ${fpShort.value}`
  const svg =
    `<svg xmlns="http://www.w3.org/2000/svg" width="320" height="190">` +
    `<text x="16" y="120" transform="rotate(-20 160 95)" fill="rgba(14,116,144,0.055)" ` +
    `font-size="19" font-family="Microsoft YaHei,sans-serif">${text}</text></svg>`
  return { backgroundImage: `url("data:image/svg+xml,${encodeURIComponent(svg)}")` }
})

async function copyFingerprint() {
  const fp = brand.value?.fingerprint
  if (!fp) return
  try {
    await navigator.clipboard.writeText(fp)
    ElMessage.success(`已复制授权指纹 ${fp}`)
  } catch {
    ElMessage.info(`授权指纹：${fp}（请手动记录）`)
  }
}

onMounted(load)
</script>

<template>
  <div v-loading="loading" class="about" :style="watermark">
    <el-card shadow="never">
      <div class="about-hero">
        <BrandLogo :size="58" :show-text="false" />
        <div class="about-hero-text">
          <h2>{{ brand?.title ?? 'DocFlow 文流' }}</h2>
          <p class="hint">{{ brand?.subtitle }}</p>
          <div class="tags">
            <el-tag size="small" type="info">版本 {{ brand?.version ?? '—' }}</el-tag>
            <el-tag size="small" type="info">{{ brand?.mode === 'desktop_exe' ? '桌面版 DocFlow.exe' : '源码运行' }}</el-tag>
            <el-tag size="small" type="success">{{ brand?.license_name ?? 'PolyForm Noncommercial 1.0.0' }}</el-tag>
          </div>
        </div>
      </div>
      <el-descriptions :column="1" border size="small" class="desc">
        <el-descriptions-item label="作者">
          <a :href="brand?.author_url" target="_blank" rel="noreferrer">{{ brand?.author }}</a>
        </el-descriptions-item>
        <el-descriptions-item label="项目主页">
          <a :href="brand?.repo_url" target="_blank" rel="noreferrer">{{ brand?.repo_url }}</a>
        </el-descriptions-item>
        <el-descriptions-item label="版权声明">{{ brand?.copyright }}</el-descriptions-item>
      </el-descriptions>
    </el-card>

    <el-card shadow="never" class="mt">
      <template #header><b>授权与溯源</b></template>
      <el-alert :title="brand?.license_note ?? ''" type="warning" :closable="false" show-icon class="mb" />
      <el-descriptions :column="1" border size="small">
        <el-descriptions-item label="授权指纹">
          <code class="fp">{{ brand?.fingerprint ?? '—' }}</code>
          <el-button link type="primary" size="small" @click="copyFingerprint">复制</el-button>
          <span v-if="brand && !brand.fingerprint_persisted" class="hint small">
            {{ brand.fingerprint_note }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item label="授权对象">
          {{ brand?.licensee || '非商业授权使用（未登记具体对象）' }}
        </el-descriptions-item>
        <el-descriptions-item label="本机安装时间">{{ brand?.install_created_at || '—' }}</el-descriptions-item>
        <el-descriptions-item label="许可证">
          <a :href="brand?.license_url" target="_blank" rel="noreferrer">{{ brand?.license_name }}</a>
        </el-descriptions-item>
        <el-descriptions-item label="必需声明">
          <span class="small">{{ brand?.required_notice }}</span>
        </el-descriptions-item>
      </el-descriptions>
      <p class="hint mt">
        指纹由本机首次运行时生成，仅保存在本机数据目录，不联网上传、不包含任何文档内容；
        重装软件或清空数据目录后会重新生成。商业使用（含收费交付、转卖、打包分发）
        请联系作者取得书面授权。
      </p>
    </el-card>

    <el-card shadow="never" class="mt">
      <template #header><b>许可条款全文</b></template>
      <el-tabs v-model="tab">
        <el-tab-pane label="中文摘要" name="zh">
          <pre class="license">{{ license?.zh_text || '未找到 LICENSE.zh.txt' }}</pre>
        </el-tab-pane>
        <el-tab-pane label="English (official)" name="en">
          <pre class="license">{{ license?.text || '未找到 LICENSE 文件' }}</pre>
        </el-tab-pane>
      </el-tabs>
    </el-card>
  </div>
</template>

<style scoped>
.about { min-height: 100%; padding-bottom: 20px; }
.mt { margin-top: 14px; }
.mb { margin-bottom: 14px; }
/* 刻意不叫 .hero：那是 main.css 里的全局深色横幅类，会把标题压成黑底黑字 */
.about-hero { display: flex; align-items: center; gap: 16px; }
.about-hero-text { min-width: 0; }
.about-hero-text h2 { margin: 0 0 4px; font-size: 20px; color: var(--df-ink); }
.tags { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; }
.desc { margin-top: 16px; }
.fp { font-size: 15px; font-weight: 600; letter-spacing: .5px; color: var(--df-green-deep); margin-right: 8px; }
.hint { font-size: 12.5px; color: var(--el-text-color-secondary); line-height: 1.7; }
.small { font-size: 12px; margin-left: 8px; }
.license { max-height: 420px; overflow: auto; white-space: pre-wrap; word-break: break-word;
  font-size: 12.5px; line-height: 1.75; color: var(--df-ink-2); background: var(--df-surface-2);
  border: 1px solid var(--df-line); border-radius: 8px; padding: 14px 16px; margin: 0; }
</style>