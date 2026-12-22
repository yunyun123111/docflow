<script setup lang="ts">
/**
 * 关于与授权：作者署名、许可证原文与本机安装指纹的集中展示位。
 *
 * 页面背景带一层极淡斜向水印（非商业使用 · 指纹前 8 位），
 * 截图或录屏即可留存授权指纹，作为纠纷举证依据；工作区页面不加水印。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { Refresh, SuccessFilled, WarningFilled } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import BrandLogo from '../components/BrandLogo.vue'
import http from '../api/client'
import { BRAND_AUTHOR, OFFICIAL_RELEASES } from '../brand'
import { formatBytes, useUpdateCheck } from '../composables/useUpdateCheck'
import { fmtTime } from '../utils/format'

const brand = ref<any>(null)
const license = ref<any>(null)
const integrity = ref<any>(null)
const loading = ref(false)
const licenseDialog = ref(false)
const licenseLoading = ref(false)
const tab = ref('zh')
const {
  updateInfo,
  checking: checkingUpdate,
  loadStatus: loadUpdateStatus,
  checkForUpdates,
  ignoreVersion,
  openDownload,
} = useUpdateCheck()

/** 单个接口失败不该拖垮整页：授权校验区恰恰是最需要独立显示的部分。 */
async function getOr(url: string) {
  try {
    return await http.get(url)
  } catch {
    return null
  }
}

async function load() {
  loading.value = true
  try {
    const [b, l, i] = await Promise.all([
      getOr('/system/brand'), getOr('/system/license'), getOr('/system/integrity'),
      loadUpdateStatus(),
    ])
    brand.value = b
    license.value = l
    integrity.value = i
  } finally {
    loading.value = false
  }
}

const updateTag = computed(() => {
  const u = updateInfo.value
  if (!u || u.status === 'idle') return { type: 'info', text: '尚未检查' }
  if (u.status === 'disabled') return { type: 'info', text: '已关闭自动检测' }
  if (u.has_update) {
    return {
      type: u.ignored ? 'info' : 'warning',
      text: `发现新版本 ${u.tag || `v${u.latest_version}`}${u.ignored ? '（已忽略提醒）' : ''}`,
    }
  }
  if (u.ok) return { type: 'success', text: '已是最新版本' }
  return { type: 'warning', text: '检查未完成' }
})

const badChecks = computed(() => ((integrity.value?.checks ?? []) as any[]).filter((c) => !c.ok))
const sealTag = computed(() => {
  if (!integrity.value) return { type: 'info', text: '未取到自检结果' }
  if (integrity.value.blocked) return { type: 'danger', text: '署封校验失败' }
  if (badChecks.value.length) return { type: 'warning', text: `${badChecks.value.length} 项提示` }
  return { type: 'success', text: '署封完好' }
})
/** 换皮对撞：前端静态署名 vs 后端封印解码署名，不一致就是被人动过。 */
const reskin = computed(() =>
  !!brand.value?.author && brand.value.author !== BRAND_AUTHOR)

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

async function openLicense() {
  licenseDialog.value = true
  if (license.value) return
  licenseLoading.value = true
  try {
    license.value = await getOr('/system/license')
  } finally {
    licenseLoading.value = false
  }
}

// ---------- 应用内更新（仅 Windows 打包桌面版） ----------
const updProgress = ref<any>(null)
let updTimer: any = null
const updBusy = computed(() =>
  ['downloading', 'verifying', 'ready', 'applying'].includes(updProgress.value?.state || ''))
const updPct = computed(() => {
  const p = updProgress.value
  if (!p) return 0
  if (['verifying', 'ready', 'applying'].includes(p.state)) return 100
  if (p.total > 0) return Math.min(100, Math.round((Number(p.received || 0) / Number(p.total)) * 100))
  return 0
})
const updStatusText = computed(() => {
  const p = updProgress.value
  if (!p) return ''
  if (p.state === 'applying') return '正在退出并应用更新，程序将自动重启…'
  if (p.state === 'ready') return '更新包已校验，即将重启并应用更新…'
  return p.message || ''
})

async function pollUpdateProgress() {
  clearTimeout(updTimer)
  try {
    updProgress.value = await http.get('/system/update/progress')
  } catch { /* 进程即将退出时请求可能失败，忽略 */ }
  const st = updProgress.value?.state
  if (['downloading', 'verifying', 'ready', 'applying'].includes(st || '')) {
    updTimer = setTimeout(pollUpdateProgress, 700)
  } else if (st === 'error') {
    ElMessage.error(updProgress.value?.message || '更新失败')
  }
}

async function startAppUpdate() {
  try {
    await ElMessageBox.confirm(
      '将下载更新包，校验通过后程序会自动退出、替换并重启。请先保存正在进行的操作。',
      '下载并更新', { type: 'warning', confirmButtonText: '下载并更新', cancelButtonText: '取消' })
  } catch { return }
  const r: any = await http.post('/system/update/start')
  updProgress.value = r
  if (r.supported === false) {
    ElMessage.info(r.message || '仅 Windows 打包桌面版支持应用内更新，请前往发布页下载')
    return
  }
  if (r.error && r.state !== 'downloading') {
    ElMessage.error(r.message || '无法开始更新')
    return
  }
  ElMessage.info('已开始下载更新包')
  pollUpdateProgress()
}

onMounted(load)
onUnmounted(() => clearTimeout(updTimer))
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
      <template #header>
        <div class="upd-head">
          <div>
            <b>版本更新</b>
            <el-tag :type="updateTag.type" size="small" effect="light" class="hdr-tag">{{ updateTag.text }}</el-tag>
          </div>
          <el-button size="small" type="primary" plain :icon="Refresh" :loading="checkingUpdate"
                     @click="checkForUpdates({ force: true })">
            检查更新
          </el-button>
        </div>
      </template>

      <div class="upd-meta">
        <span>当前版本：<b>v{{ updateInfo?.current_version || brand?.version || '—' }}</b></span>
        <span v-if="updateInfo?.latest_version">最新版本：<b>{{ updateInfo.tag || `v${updateInfo.latest_version}` }}</b></span>
        <span v-if="updateInfo?.checked_at" class="hint">上次检查：{{ fmtTime(updateInfo.checked_at, true) }}</span>
        <span class="hint">自动检测：{{ updateInfo?.auto_check_enabled === false ? '已关闭' : '已开启' }}</span>
      </div>

      <el-alert v-if="updateInfo?.has_update" type="warning" :closable="false" show-icon class="mt">
        <template #title>
          <span>
            发现新版本 {{ updateInfo.release_name || updateInfo.tag || `v${updateInfo.latest_version}` }}
            <span v-if="updateInfo.published_at" class="hint" style="margin-left: 8px">
              发布于 {{ fmtTime(updateInfo.published_at) }}
            </span>
          </span>
        </template>
        <template #default>
          <pre v-if="updateInfo.release_notes" class="release-notes">{{ updateInfo.release_notes }}</pre>
          <div class="upd-actions">
            <el-button v-if="updateInfo.recommended_asset" size="small" type="primary"
                       @click="openDownload(updateInfo.recommended_asset.download_url)">
              下载 {{ updateInfo.recommended_asset.name }}
              <span v-if="updateInfo.recommended_asset.size">（{{ formatBytes(updateInfo.recommended_asset.size) }}）</span>
            </el-button>
            <el-button v-if="updateInfo.app_update_supported" size="small" type="success"
                       :disabled="updBusy" @click="startAppUpdate">
              下载并更新
            </el-button>
            <el-button size="small" plain @click="openDownload(updateInfo.release_url)">前往发布页</el-button>
            <el-button v-if="!updateInfo.ignored" size="small" text
                       @click="ignoreVersion(updateInfo.latest_version)">
              忽略此版本提醒
            </el-button>
            <el-button v-else size="small" text type="primary" @click="ignoreVersion('')">
              恢复此版本提醒
            </el-button>
          </div>
          <div v-if="(updateInfo.assets?.length || 0) > 1" class="asset-list">
            <span class="hint">全部安装包：</span>
            <el-button v-for="a in updateInfo.assets" :key="a.name" link type="primary" size="small"
                       @click="openDownload(a.download_url)">
              {{ a.name }}<span v-if="a.size">（{{ formatBytes(a.size) }}）</span>
            </el-button>
          </div>
          <div v-if="updProgress && updProgress.state !== 'idle'" class="upd-progress">
            <el-progress :percentage="updPct" :stroke-width="8" :show-text="updPct > 0"
                         :status="updProgress.state === 'error' ? 'exception' : (['ready', 'applying'].includes(updProgress.state) ? 'success' : undefined)" />
            <div class="hint" style="margin-top: 4px">
              {{ updStatusText }}
              <span v-if="updProgress.total">（{{ formatBytes(updProgress.received || 0) }} / {{ formatBytes(updProgress.total) }}）</span>
              <span v-if="updProgress.state === 'applying'">即将重启，请稍候…</span>
            </div>
          </div>
        </template>
      </el-alert>

      <el-alert v-else-if="updateInfo?.status === 'error' && updateInfo.error" type="info" :closable="false"
                show-icon class="mt" :title="updateInfo.error">
        <template #default>
          <el-button link type="primary" size="small" @click="openDownload(updateInfo.release_url)">
            在浏览器中打开 GitHub Releases
          </el-button>
        </template>
      </el-alert>

      <p v-else-if="updateInfo?.ok && !updateInfo.has_update" class="hint mt8" style="margin-bottom: 0">
        当前运行的 v{{ updateInfo.current_version }} 已是最新正式版本。
        <el-button link type="primary" size="small" @click="openDownload(updateInfo.release_url)">
          查看历史发布说明
        </el-button>
      </p>
      <p v-else class="hint mt8" style="margin-bottom: 0">
        点击右上角「检查更新」，将从官方发布渠道获取最新版本信息（不上传任何本机文件或文档数据）。
      </p>
    </el-card>

    <el-card v-if="integrity" shadow="never" class="mt">
      <template #header>
        <b>授权校验</b>
        <el-tag :type="sealTag.type" size="small" effect="light" class="hdr-tag">{{ sealTag.text }}</el-tag>
        <el-tag :type="integrity.seal_compiled ? 'success' : 'info'" size="small" effect="plain" class="hdr-tag">
          封印：{{ integrity.seal_compiled ? '二进制（Nuitka）' : '源码' }}
        </el-tag>
      </template>
      <el-alert v-if="integrity.blocked" type="error" :closable="false" show-icon class="mb"
                title="署名封印校验失败，这一份副本已被人为改动"
                :description="integrity.reason + '。请从作者官方渠道重新下载；若你为此付过费，可向卖家索退并举报侵权。'" />
      <el-alert v-else-if="reskin" type="error" :closable="false" show-icon class="mb"
                :title="`界面署名（${BRAND_AUTHOR}）与程序内署名（${brand?.author}）不一致`"
                description="说明这个安装包的前端或后端被单独改过，不是作者发布的原始包。" />
      <el-alert v-if="integrity.stale" type="warning" :closable="false" show-icon class="mb"
                :title="`这个版本发布于 ${integrity.release_date}，已 ${integrity.age_days} 天未更新`"
                :description="integrity.notice || ''">
        <template #default>
          <p class="hint">{{ integrity.notice }}</p>
          <a :href="brand?.releases_url || OFFICIAL_RELEASES" target="_blank" rel="noreferrer">
            前往官方渠道免费下载最新版</a>
        </template>
      </el-alert>
      <ul class="checks">
        <li v-for="c in integrity.checks" :key="c.id">
          <el-icon :size="14" :color="c.ok ? '#0E7490' : (c.fatal ? '#DC2626' : '#D97706')">
            <SuccessFilled v-if="c.ok" /><WarningFilled v-else />
          </el-icon>
          <span class="chk-detail">{{ c.detail }}</span>
          <span v-if="c.path" class="chk-path">{{ c.path }}</span>
        </li>
      </ul>
      <p class="hint mt8">
        校验只看署名与许可文本，不读取任何文档内容与密钥；
        发布日期 {{ integrity.release_date }}，超过 {{ integrity.stale_after_days }} 天会提示回官方渠道取最新版。
      </p>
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
          <el-button link type="primary" size="small" class="license-link" @click="openLicense">
            查看许可条款全文
          </el-button>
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

    <el-dialog v-model="licenseDialog" title="许可条款全文" width="min(760px, 92vw)" top="6vh" destroy-on-close>
      <div v-loading="licenseLoading">
        <el-tabs v-model="tab">
          <el-tab-pane label="中文摘要" name="zh">
            <pre class="license">{{ license?.zh_text || '未找到 LICENSE.zh.txt' }}</pre>
          </el-tab-pane>
          <el-tab-pane label="English (official)" name="en">
            <pre class="license">{{ license?.text || '未找到 LICENSE 文件' }}</pre>
          </el-tab-pane>
        </el-tabs>
      </div>
    </el-dialog>
  </div>
</template>

<style scoped>
.about { min-height: 100%; padding-bottom: 20px; }
.hdr-tag { margin-left: 10px; }
.checks { list-style: none; margin: 0; padding: 0; }
.checks li { display: flex; align-items: baseline; gap: 8px; font-size: 13px;
  color: var(--df-ink-2); padding: 5px 0; border-bottom: 1px dashed var(--df-line); }
.checks li:last-child { border-bottom: 0; }
.chk-detail { flex: 1; min-width: 0; }
.chk-path { font-size: 11.5px; color: var(--el-text-color-secondary); word-break: break-all; }
.mt8 { margin-top: 8px; }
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
.license-link { margin-left: 12px; }
.license { max-height: 60vh; overflow: auto; white-space: pre-wrap; word-break: break-word;
  font-size: 12.5px; line-height: 1.75; color: var(--df-ink-2); background: var(--df-surface-2);
  border: 1px solid var(--df-line); border-radius: 8px; padding: 14px 16px; margin: 0; }
.upd-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.upd-meta { display: flex; align-items: center; gap: 16px; flex-wrap: wrap; font-size: 13px; color: var(--df-ink-2); }
.upd-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
.asset-list { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 6px; }
.upd-progress { margin-top: 10px; max-width: 520px; }
.release-notes { max-height: 180px; overflow: auto; white-space: pre-wrap; word-break: break-word;
  font-size: 12.5px; line-height: 1.6; color: var(--df-ink-2); background: var(--df-surface);
  border: 1px solid var(--df-line); border-radius: 8px; padding: 10px 12px; margin: 6px 0 0; }
</style>