import { expect, test, type Page } from '@playwright/test'

type Call = { method: string; path: string }

async function mockApi(page: Page, options: { passwordRequired?: boolean } = {}) {
  const calls: Call[] = []
  let approved = false
  let reconciled = false
  await page.route('http://127.0.0.1:4178/api/**', async (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname.replace('/api', '')
    calls.push({ method: request.method(), path })
    let body: any = {}
    if (path === '/auth/status') body = { password_required: !!options.passwordRequired }
    else if (path === '/auth/login') body = { token: 'playwright-local-token' }
    else if (path === '/dashboard/overview') body = { need_review: 1 }
    else if (path === '/system/status') body = { level: 'ok', summary: { ok: 1, warn: 0, error: 0, info: 0 }, issues: [] }
    else if (path === '/system/info') body = { version: 'test', frozen: false, mode: 'source', data_dir: '.', frontend_bundled: true }
    else if (path === '/system/components') body = { watcher: { running: false, dirs: [] }, email: { running: false }, recon: { running: false }, pipeline_running: false, keep_original_files: true, active_job: null }
    else if (path === '/update/status') body = { checked_at: null, update: null }
    else if (path === '/processing/inbox/check') body = { count: 0, bytes: 0, empty_files: [] }
    else if (path === '/processing/jobs/current') body = null
    else if (path === '/processing/jobs/77') body = { id: 77, kind: 'upload', status: 'completed', total: 1, processed: 1, archived: 1, need_review: 0, duplicate: 0, failed: 0 }
    else if (path === '/processing/jobs/77/documents') body = [{ id: 77, original_filename: 'sample.txt', current_filename: 'sample.txt', status: 'archived', file_type: 'txt', document_type: '合同', confidence: 0.9 }]
    else if (path === '/documents/upload') body = { saved: ['sample.txt'], rejected: [], job: { id: 77, total: 1 } }
    else if (path === '/review') body = approved ? [] : [{ id: 12, filename: 'review.txt', document_type: '合同', confidence: 0.62, confidence_detail: { rule: 0.7 }, suggested_category_id: 1, fingerprint: 'fp-12' }]
    else if (path === '/review/clusters') body = []
    else if (path === '/review/12') body = { id: 12, original_filename: 'review.txt', current_filename: 'review.txt', document_type: '合同', suggested_category_id: 1, confidence: 0.62, fields: [], field_definitions: [], field_issues: [], parse_warnings: [], status: 'need_review' }
    else if (path === '/review/12/naming') body = { preview: '2026_合同_review.txt', segments: ['合同'], source: 'default' }
    else if (path === '/review/12/approve') { approved = true; body = { ok: true, id: 12, path: 'archive/review.txt', learning: {} } }
    else if (path === '/categories/flat') body = [{ id: 1, path: '合同/销售' }]
    else if (path === '/documents/types') body = ['合同']
    else if (path === '/rules/templates/rename' || path === '/rules/learning/suggestions') body = []
    else if (path === '/preview/12') body = { kind: 'text', exists: true, mime: 'text/plain', file_url: '/api/preview/12/file', text_url: '/api/preview/12/text' }
    else if (path === '/reconciliation/ledgers') body = []
    else if (path === '/reconciliation/runs') {
      if (request.method() === 'POST') { reconciled = true; body = { id: 9, source: 'archive', counts: {} } }
      else body = reconciled ? [{ id: 9, source: 'archive', counts: {}, finished_at: new Date().toISOString() }] : []
    } else if (path === '/reconciliation/runs/9/diffs') body = []
    else if (path === '/settings') body = {
      document_root: 'C:/archive', inbox_root: 'C:/inbox', recycle_root: 'C:/recycle', backup_root: 'C:/backup', ledger_root: 'C:/ledgers', sample_root: 'C:/samples',
      archive_template: '{category}/{year}', rename_template: '{title}', auto_archive_threshold: 0.85, review_threshold: 0.6, weights: { rule: 0.4, field: 0.2, keyword: 0.15, ai: 0.25 },
      allow_overwrite: false, keep_original_files: true, recycle_retention_days: 30, max_workers: 4, queue_worker_processes: 1, max_upload_mb: 200, ocr_enabled: false, ocr_max_pages: 20,
      ai: { enabled: false, base_url: '', model: '', timeout: 60, disable_thinking: true, api_key_set: false }, watch: { enabled: false, dirs: [], interval: 30 }, seal_detect_enabled: false,
      email: { enabled: false, host: '', port: 993, ssl: true, user: '', password_set: false, poll_interval: 120, sender_whitelist: '', subject_prefix: '' },
      recon: { enabled: false, interval_minutes: 360 }, our_company: '', recon_payment_tolerance_pct: 0.01, bundle: { merge_suggest_enabled: true, amount_tolerance: 0.05, date_window_days: 30 },
      auto_backup: { enabled: false, keep: 7 }, update: { enabled: false, custom_url: '' }, host: '127.0.0.1', access_password_set: false,
    }
    else if (path === '/backup/list') body = []
    else if (path === '/backup/inventory') body = { total_files: 0, total_bytes: 0, database: { size: 0, doc_count: 0, bundle_count: 0 }, areas: [] }
    else if (path === '/backup/inspect') body = { filename: 'test.zip', created_at: new Date().toISOString(), app_version: 'test', db_integrity: 'ok', required_bytes: 1, free_bytes: 100_000_000, space_ok: true, include_documents: false, conflict_count: 0, diff_conflict_count: 0 }
    else if (path === '/backup/restore') body = { restored_documents: 0 }
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })
  })
  return calls
}

test('login accepts the local password and opens the workspace', async ({ page }) => {
  const calls = await mockApi(page, { passwordRequired: true })
  await page.goto('/')
  await page.getByPlaceholder('访问密码').fill('local-test-password')
  await page.getByRole('button', { name: '进入' }).click()
  await expect(page.getByText('DocFlow 登录')).toBeHidden()
  await expect(page.locator('h1')).toContainText('看板')
  expect(calls).toContainEqual({ method: 'POST', path: '/auth/login' })
})

test('upload submits a file and shows the completed archive result', async ({ page }) => {
  const calls = await mockApi(page)
  await page.goto('/organize')
  await page.locator('input[type=file]').first().setInputFiles({ name: 'sample.txt', mimeType: 'text/plain', buffer: Buffer.from('合同编号 HT-2026-77') })
  await expect(page.getByText('sample.txt', { exact: true }).first()).toBeVisible()
  expect(calls).toContainEqual({ method: 'POST', path: '/documents/upload' })
})

test('reviewer confirms a document archive', async ({ page }) => {
  const calls = await mockApi(page)
  await page.goto('/review')
  await expect(page.getByText('review.txt', { exact: true }).first()).toBeVisible()
  const archive = page.getByRole('button', { name: /归档 \(A\)/ })
  await expect(archive).toBeEnabled()
  await archive.click()
  await expect(page.getByText('审核队列已清空')).toBeVisible()
  expect(calls).toContainEqual({ method: 'POST', path: '/review/12/approve' })
})

test('runs reconciliation and loads the new result', async ({ page }) => {
  const calls = await mockApi(page)
  await page.goto('/reconciliation')
  await page.getByRole('button', { name: '运行对账' }).click()
  await expect(page.getByText(/对账完成/)).toBeVisible()
  expect(calls).toContainEqual({ method: 'POST', path: '/reconciliation/runs' })
  await expect.poll(() => calls.some((call) => call.method === 'GET' && call.path === '/reconciliation/runs/9/diffs')).toBe(true)
})

test('checks and restores a backup package', async ({ page }) => {
  const calls = await mockApi(page)
  await page.goto('/settings')
  await page.getByRole('tab', { name: '备份与维护' }).click()
  await page.getByRole('button', { name: '上传备份包恢复' }).click()
  await page.locator('input[type=file][accept=".zip"]').setInputFiles({ name: 'test.zip', mimeType: 'application/zip', buffer: Buffer.from('mock archive') })
  await expect(page.getByText('test.zip', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '确认恢复' }).click()
  await expect(page.getByText('恢复完成：归档 0 份')).toBeVisible()
  expect(calls).toContainEqual({ method: 'POST', path: '/backup/inspect' })
  expect(calls).toContainEqual({ method: 'POST', path: '/backup/restore' })
})
