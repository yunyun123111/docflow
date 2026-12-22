import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import http, { desktop } from '../api/client'
import { OFFICIAL_RELEASES } from '../brand'

export interface UpdateAsset {
  name: string
  size: number
  download_url: string
  sha256?: string
}

export interface UpdateStatus {
  ok: boolean
  status: 'up_to_date' | 'update_available' | 'error' | 'idle' | 'disabled'
  current_version: string
  latest_version: string
  tag: string
  has_update: boolean
  ignored: boolean
  should_notify: boolean
  ignored_version: string
  auto_check_enabled: boolean
  custom_url: string
  source_url: string
  release_url: string
  release_name: string
  release_notes: string
  published_at: string
  prerelease: boolean
  assets: UpdateAsset[]
  recommended_asset: UpdateAsset | null
  checked_at: string
  cached: boolean
  error: string
  /** 是否支持应用内下载并替换（仅打包后的 Windows 桌面版为 true） */
  app_update_supported?: boolean
}

const updateInfo = ref<UpdateStatus | null>(null)
const checking = ref(false)

export function formatBytes(bytes?: number): string {
  const n = Number(bytes || 0)
  if (!n || n <= 0) return ''
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}

export function useUpdateCheck() {
  const hasUpdate = computed(() => !!updateInfo.value?.has_update)
  const shouldNotify = computed(() => !!updateInfo.value?.should_notify)

  async function loadStatus(): Promise<UpdateStatus | null> {
    try {
      const r: UpdateStatus = await http.get('/system/update')
      updateInfo.value = r
      return r
    } catch {
      return null
    }
  }

  async function checkForUpdates(options: { force?: boolean; silent?: boolean } = {}): Promise<UpdateStatus | null> {
    const force = options.force ?? true
    const silent = options.silent ?? false
    if (checking.value) return updateInfo.value
    checking.value = true
    try {
      const r: UpdateStatus = await http.post('/system/update/check', null, { params: { force } })
      updateInfo.value = r
      if (!silent) {
        if (r.has_update) {
          ElMessage.success(`发现新版本 ${r.tag || `v${r.latest_version}`}`)
        } else if (r.ok) {
          ElMessage.success(`当前已是最新版本 v${r.current_version}`)
        } else if (r.error) {
          ElMessage.warning(r.error)
        }
      }
      return r
    } catch {
      return null
    } finally {
      checking.value = false
    }
  }

  async function ignoreVersion(version: string): Promise<UpdateStatus | null> {
    try {
      const r: UpdateStatus = await http.post('/system/update/ignore', { version })
      updateInfo.value = r
      ElMessage.info(version ? `已忽略 v${version.replace(/^v/i, '')} 的更新提醒` : '已恢复版本更新提醒')
      return r
    } catch {
      return null
    }
  }

  async function openDownload(url?: string): Promise<void> {
    const target = url || updateInfo.value?.release_url || OFFICIAL_RELEASES
    await desktop.openExternal(target)
  }

  return {
    updateInfo,
    checking,
    hasUpdate,
    shouldNotify,
    loadStatus,
    checkForUpdates,
    ignoreVersion,
    openDownload,
  }
}
