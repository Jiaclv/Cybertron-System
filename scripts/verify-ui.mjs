import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { createRequire } from 'node:module'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'
import fs from 'node:fs/promises'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const appRoot = path.join(root, 'app')
const output = path.join(root, 'verification')
await fs.mkdir(output, { recursive: true })
const require = createRequire(path.join(appRoot, 'package.json'))
const { chromium } = require('playwright')
const python = path.join(root, '.venv', 'Scripts', 'python.exe')
const database = path.join(output, 'browser-test.db')
// 每次都用全新数据库：上一轮的评审结果会让"未判断时禁止批准"之类的断言失真。
for (const stale of [database, `${database}-wal`, `${database}-shm`]) await fs.rm(stale, { force: true })
const server = spawn(python, ['-m', 'uvicorn', 'server.main:app', '--host', '127.0.0.1', '--port', '7100'], {
  cwd: root,
  env: { ...process.env, CYBERTRON_DB_PATH: database, CYBERTRON_EMBEDDING_PROVIDER: 'local' },
  stdio: ['ignore', 'pipe', 'pipe'],
  windowsHide: true,
})
let logs = ''
server.stdout.on('data', chunk => { logs += chunk })
server.stderr.on('data', chunk => { logs += chunk })
let browser
const errors = []
const badResponses = []
const base = 'http://127.0.0.1:7100'

try {
  let ready = false
  for (let attempt = 0; attempt < 80; attempt += 1) {
    try {
      const response = await fetch(`${base}/api/health`)
      if (response.ok) { ready = true; break }
    } catch { /* service is starting */ }
    await new Promise(resolve => setTimeout(resolve, 250))
  }
  assert.ok(ready, `API did not start. Logs: ${logs}`)
  browser = await chromium.launch({ executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true, args: ['--no-sandbox'] })
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 1 })
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
  page.on('pageerror', error => errors.push(error.message))
  page.on('response', response => { if (response.status() >= 400) badResponses.push(`${response.status()} ${response.url()}`) })
  await page.goto(base, { waitUntil: 'networkidle' })
  await page.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  assert.match(await page.locator('.metric-grid').innerText(), /需求候选/)
  await page.screenshot({ path: path.join(output, 'overview-desktop.png'), fullPage: true })

  // Main CTA leads to the real document workflow.
  await page.getByRole('button', { name: '导入招标文件' }).click()
  await page.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  const unique = Date.now()
  await page.locator('input[type=file]').setInputFiles({
    name: '浏览器验收.txt', mimeType: 'text/plain',
    buffer: Buffer.from(`端到端验证 ${unique}\n设备应支持远程告警。\n供应商必须提供中文测试报告。`, 'utf8'),
  })
  await page.getByText('已解析「浏览器验收.txt」', { exact: false }).waitFor()
  const uploadedRow = page.locator('.document-row').filter({ hasText: '浏览器验收.txt' })
  await uploadedRow.getByRole('button', { name: '查看解析' }).click()
  await page.getByRole('dialog', { name: '文档解析详情' }).waitFor()
  await page.getByText('设备应支持远程告警。', { exact: false }).first().waitFor()
  await page.screenshot({ path: path.join(output, 'document-viewer.png'), fullPage: true })
  await page.keyboard.press('Escape')
  await page.getByRole('dialog', { name: '文档解析详情' }).waitFor({ state: 'hidden' })
  page.once('dialog', dialog => dialog.accept())
  await uploadedRow.getByRole('button', { name: '删除 浏览器验收.txt' }).click()
  await uploadedRow.waitFor({ state: 'detached' })

  // Review drawer: unknown approval is disabled; saving a real patch creates a revision.
  await page.getByRole('button', { name: '需求评审', exact: true }).click()
  await page.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  assert.ok(await page.locator('.requirement-table tbody tr').count() >= 20)
  await page.locator('.requirement-cell').first().click()
  const drawer = page.getByRole('dialog', { name: /需求 REQ-/ })
  await drawer.waitFor()
  assert.ok(await drawer.getByRole('button', { name: '确认并批准' }).isDisabled())
  await drawer.getByLabel('符合性判断').selectOption('partial')
  await drawer.getByLabel('工作流状态').selectOption('in_review')
  await drawer.getByLabel('负责人').fill('浏览器验收员')
  await drawer.getByLabel('评审意见').fill('已验证来源定位、表单保存与审计版本。')
  await drawer.getByRole('button', { name: '保存评审' }).click()
  await page.getByText('已保存，修订版本 2', { exact: false }).waitFor()
  await page.screenshot({ path: path.join(output, 'requirement-review.png'), fullPage: true })
  // Reviewer navigation: the drawer steps to the next requirement without closing.
  const firstId = await drawer.locator('h2').innerText()
  await drawer.getByRole('button', { name: '下一条' }).click()
  await page.getByRole('dialog', { name: /需求 REQ-/ }).locator('h2').waitFor()
  const secondId = await page.getByRole('dialog', { name: /需求 REQ-/ }).locator('h2').innerText()
  assert.notEqual(firstId, secondId, 'next button did not move to another requirement')
  // Locating the source highlights the exact block inside the document viewer.
  await page.getByRole('dialog', { name: /需求 REQ-/ }).getByRole('button', { name: '在原文中定位' }).click()
  await page.getByRole('dialog', { name: '文档解析详情' }).waitFor()
  await page.locator('.source-block.focused').waitFor()
  assert.match(await page.locator('.source-block.focused').innerText(), /\S/, 'focused block is empty')
  await page.getByLabel('显示块编号').check()
  assert.ok((await page.locator('.source-block code').count()) > 0, 'block ids were not shown')
  await page.screenshot({ path: path.join(output, 'source-highlight.png'), fullPage: true })
  await page.keyboard.press('Escape')
  await page.getByRole('dialog', { name: '文档解析详情' }).waitFor({ state: 'hidden' })
  await page.getByRole('button', { name: '需求评审', exact: true }).click()
  // Source filter narrows the matrix to LLM-sourced or rule-sourced rows only.
  await page.getByLabel('抽取来源').selectOption('rules')
  assert.ok((await page.locator('.requirement-table tbody tr').count()) > 0)
  await page.getByLabel('抽取来源').selectOption('llm')
  if (await page.locator('.requirement-table tbody tr').count() > 0) {
    assert.equal(await page.locator('.source-tag.rules').count(), 0, 'rule-sourced rows leaked into the LLM filter')
  }
  await page.getByLabel('抽取来源').selectOption('')
  const downloadEvent = page.waitForEvent('download')
  await page.getByRole('link', { name: '导出 CSV' }).click()
  const download = await downloadEvent
  assert.equal(download.suggestedFilename(), 'cybertron-requirements.csv')

  // Hybrid search is a real API request and result opens the same review object.
  await page.getByRole('button', { name: '混合检索', exact: true }).click()
  const searchInput = page.getByRole('textbox', { name: '检索需求' })
  await searchInput.fill('套管爬电比距')
  await Promise.all([
    page.waitForResponse(response => response.url().endsWith('/api/search') && response.request().method() === 'POST'),
    page.getByRole('button', { name: '检索', exact: true }).click(),
  ])
  await page.locator('.search-result').first().waitFor()
  assert.ok(await page.locator('.search-result').count() > 0)
  assert.match(await page.locator('.search-results').innerText(), /套管/)
  await page.screenshot({ path: path.join(output, 'search-desktop.png'), fullPage: true })
  await page.locator('.search-result').first().click()
  const similarDrawer = page.getByRole('dialog', { name: /需求 REQ-/ })
  await similarDrawer.waitFor()
  await Promise.all([
    page.waitForResponse(response => response.url().endsWith('/api/search') && response.request().method() === 'POST'),
    similarDrawer.getByRole('button', { name: /检索相似需求/ }).click(),
  ])
  await page.locator('.search-result').first().waitFor()

  // Embedding test and atomic reindex invoke the active provider.
  await page.getByRole('button', { name: '模块与接入', exact: true }).click()
  await page.getByRole('button', { name: '测试当前 Embedding' }).click()
  await page.getByText('真实向量返回成功', { exact: true }).waitFor()
  assert.match(await page.locator('.test-success').first().innerText(), /256 维/)
  page.once('dialog', dialog => dialog.accept())
  await page.getByRole('button', { name: '重建当前模型索引' }).click()
  await page.getByText(/已使用 local-hash-v1 重建 \d+ 条索引/).waitFor()
  await page.locator('.toast').getByRole('button', { name: '关闭提示' }).click()
  await page.getByRole('button', { name: '复制环境变量模板' }).click()
  await page.getByRole('button', { name: '已复制模板' }).waitFor()
  await page.locator('.toast').getByRole('button', { name: '关闭提示' }).click()
  await page.screenshot({ path: path.join(output, 'modules-desktop.png'), fullPage: true })

  // Responsive route: phone navigation, requirement cards, and no page-level overflow.
  await page.setViewportSize({ width: 375, height: 812 })
  await page.getByRole('button', { name: '打开导航' }).click()
  await page.locator('.mobile-sidebar').getByRole('button', { name: '工作台总览' }).click()
  await page.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  await page.screenshot({ path: path.join(output, 'overview-mobile.png'), fullPage: true })
  let dimensions = await page.evaluate(() => ({ scroll: document.documentElement.scrollWidth, inner: window.innerWidth }))
  assert.ok(dimensions.scroll <= dimensions.inner, `Mobile overview overflow: ${JSON.stringify(dimensions)}`)
  await page.getByRole('button', { name: '打开导航' }).click()
  await page.locator('.mobile-sidebar').getByRole('button', { name: '需求评审' }).click()
  await page.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  await page.screenshot({ path: path.join(output, 'requirements-mobile.png'), fullPage: true })
  dimensions = await page.evaluate(() => ({ scroll: document.documentElement.scrollWidth, inner: window.innerWidth }))
  assert.ok(dimensions.scroll <= dimensions.inner, `Mobile requirements overflow: ${JSON.stringify(dimensions)}`)

  const resources = await page.evaluate(() => performance.getEntriesByType('resource').map(entry => ({ name: entry.name, duration: entry.duration })))
  assert.deepEqual(errors, [], `Browser console errors: ${errors.join('\n')}`)
  assert.deepEqual(badResponses, [], `HTTP errors: ${badResponses.join('\n')}`)
  console.log('PASS: overview, upload, parse, source viewer, delete, review guard, save, audit revision, search, drawer, embedding test')
  console.log('PASS: desktop 1440px and mobile 375px; no full-page horizontal overflow')
  console.log(`PASS: zero console errors, zero page errors, zero HTTP >= 400; ${resources.length} resource responses observed`)
  console.log(`Screenshots: ${output}`)
} catch (error) {
  console.error(error)
  console.error(logs)
  process.exitCode = 1
} finally {
  if (browser) await browser.close()
  if (!server.killed) server.kill()
}
