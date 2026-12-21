export type DiagnosticEntry = {
  at: string
  kind: 'api' | 'runtime'
  name: string
  status?: number
  duration_ms?: number
  message?: string
}

const KEY = 'docflow_local_diagnostics_v1'
const MAX_ENTRIES = 200

export function recordDiagnostic(entry: Omit<DiagnosticEntry, 'at'>): void {
  try {
    const rows = readDiagnostics()
    rows.unshift({ ...entry, at: new Date().toISOString() })
    localStorage.setItem(KEY, JSON.stringify(rows.slice(0, MAX_ENTRIES)))
  } catch { /* 本机存储不可用时不影响业务操作 */ }
}

export function readDiagnostics(): DiagnosticEntry[] {
  try {
    const value = JSON.parse(localStorage.getItem(KEY) || '[]')
    return Array.isArray(value) ? value.slice(0, MAX_ENTRIES) : []
  } catch {
    return []
  }
}

export function clearDiagnostics(): void {
  try { localStorage.removeItem(KEY) } catch { /* 忽略 */ }
}
