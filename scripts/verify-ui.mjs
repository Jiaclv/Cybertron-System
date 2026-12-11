import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import { createRequire } from 'node:module'
import net from 'node:net'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'
import fs from 'node:fs/promises'
import { isRunning, startBackend, stopChild, waitPortFree, watch } from './verify-support.mjs'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const appRoot = path.join(root, 'app')
const output = path.join(root, 'verification')
await fs.mkdir(output, { recursive: true })
const require = createRequire(path.join(appRoot, 'package.json'))
const { chromium } = require('playwright')
const python = path.join(root, '.venv', 'Scripts', 'python.exe')
const port = 7100
const base = `http://127.0.0.1:${port}`
// 每次都用全新数据库：上一轮的评审结果会让"未判断时禁止批准"之类的断言失真。前两段各用一个库（第三段沿用第一段的），连同旧的 -wal / -shm 在开头一并清掉。
const databases = { offline: path.join(output, 'browser-test.db'), fakeLlm: path.join(output, 'browser-test-fake-llm.db') }
for (const database of Object.values(databases)) {
  for (const stale of [database, `${database}-wal`, `${database}-shm`]) await fs.rm(stale, { force: true })
}
// 验收必须离线、可重复：后端不读 .env（配置文件指向一个不存在的路径），也不继承调用方 shell 里的模型与向量配置。
const envFile = path.join(output, '.env.offline-verification')
assert.equal(await fs.stat(envFile).then(() => true, () => false), false, `${envFile} exists: verification would load it as configuration`)
const offlineEnv = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/^CYBERTRON_(LLM|EMBEDDING)_/i.test(key)))
// 工作线程数显式设成 1：上面的过滤只去掉模型与向量两个前缀，shell 里如果留着 CYBERTRON_JOB_WORKERS=0，任务会永远排队、脚本以超时失败。
const backendEnv = database => ({ ...offlineEnv, CYBERTRON_ENV_FILE: envFile, CYBERTRON_DB_PATH: database, CYBERTRON_EMBEDDING_PROVIDER: 'local', CYBERTRON_JOB_WORKERS: '1' })

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const getJson = async route => {
  const response = await fetch(`${base}${route}`)
  const text = await response.text()
  assert.ok(response.ok, `GET ${route} returned ${response.status}: ${text}`)
  return JSON.parse(text)
}
const readJob = id => getJson(`/api/analysis/jobs/${id}`)

/** 等任务走到指定状态之一（直接问接口），返回那个时刻的任务对象。 */
async function waitJob(id, statuses, predicate = () => true, timeoutMs = 90000) {
  const deadline = Date.now() + timeoutMs
  for (;;) {
    const job = await readJob(id)
    if (statuses.includes(job.status) && predicate(job)) return job
    if (Date.now() > deadline) assert.fail(`job ${id} did not reach ${statuses.join('/')} within ${timeoutMs} ms: ${JSON.stringify(job)}`)
    await sleep(250)
  }
}

/** 记录浏览器这一段的控制台错误、页面错误和 400 以上的响应。每一段用自己的页面和记录，断言互不影响。 */
function watchPage(page) {
  const record = { errors: [], badResponses: [] }
  page.on('console', message => { if (message.type() === 'error') record.errors.push(message.text()) })
  page.on('pageerror', error => record.errors.push(error.message))
  page.on('response', response => { if (response.status() >= 400) record.badResponses.push(`${response.status()} ${response.url()}`) })
  return record
}

function assertClean(record, stage) {
  assert.deepEqual(record.errors, [], `${stage}: browser console errors: ${record.errors.join('\n')}`)
  assert.deepEqual(record.badResponses, [], `${stage}: HTTP errors: ${record.badResponses.join('\n')}`)
}

/** 界面只显示真实的状态和单元计数：没有百分比形式的进度，也没有 progressbar 或 progress 元素。任务面板只在文档解析详情里，没打开时跳过。 */
async function assertNoFabricatedProgress(page) {
  assert.equal(await page.locator('[role="progressbar"], progress').count(), 0, 'a progress bar is rendered: job progress must be shown as real counts')
  for (const selector of ['.job-panel', '.document-list-panel']) {
    for (const region of await page.locator(selector).all()) {
      const text = await region.innerText()
      assert.doesNotMatch(text, /\d\s*[%％]/, `${selector} shows a percentage as progress: ${text}`)
    }
  }
}

async function assertNoPageOverflow(page, what) {
  const dimensions = await page.evaluate(() => ({ scroll: document.documentElement.scrollWidth, inner: window.innerWidth }))
  assert.ok(dimensions.scroll <= dimensions.inner, `${what} overflow: ${JSON.stringify(dimensions)}`)
}

/** 通过界面上传：返回上传接口的响应体（{id, name, page_count, block_count, parser, job}），任务 id 就在其中的 job 里。 */
async function uploadThroughUi(page, name, text, mode) {
  if (mode) await page.getByLabel('上传抽取模式').selectOption(mode)
  const uploaded = page.waitForResponse(response => response.url().endsWith('/api/documents') && response.request().method() === 'POST')
  await page.locator('input[type=file]').setInputFiles({ name, mimeType: 'text/plain', buffer: Buffer.from(text, 'utf8') })
  const response = await uploaded
  const body = await response.text()
  assert.equal(response.status(), 201, `upload of ${name} failed: ${body}`)
  // 等界面自己刷新完列表再往下走，后面的步骤不会抢在刷新之前。
  await page.getByText(`已入库「${name}」，分析任务已创建`).waitFor()
  return JSON.parse(body)
}

const freePort = () => new Promise((resolve, reject) => {
  const probe = net.createServer()
  probe.once('error', reject)
  probe.listen(0, '127.0.0.1', () => { const { port: free } = probe.address(); probe.close(() => resolve(free)) })
})

// 第二段的测试文档由脚本自己生成，不读取 server/data 下的任何文件：每行一句含"应"的短句并带不同的编号。
// CYBERTRON_LLM_UNIT_CHARS=600 时每个单元装得下 8 行左右，所以行数就决定了单元数（不少于 5）。
const requirementLines = (count, topic) => Array.from({ length: count }, (_, index) => {
  const number = String(index + 1).padStart(3, '0')
  return `${topic}第 ${number} 项：变压器应满足第 ${number} 组技术要求，并提供对应的出厂试验记录与合格证明。`
}).join('\n')

// 7100 上必须没有别的服务（例如 npm run dev 的 Vite）：就绪判定分不清应答的是不是这里拉起的后端，所以由 startBackend 先确认端口是空的，
// 并在自己拉起的进程退出时立刻失败。离线断言和之后的浏览器操作都只对着这个后端。
const first = await startBackend({ python, cwd: root, port, env: backendEnv(databases.offline) })
const children = [first.child]
const logs = [first.state]
let browser
// 脚本自己拉起的另一个进程（假模型服务）：记录输出和退出状态，结束时一并关掉。
function track(child) {
  const state = watch(child)
  children.push(child)
  logs.push(state)
  return state
}

try {
  // 离线是验收的前提，所以在这里确认，而不是只靠启动参数：一旦后端读到了模型配置，验收就可能真的去调模型。
  const llm = await (await fetch(`${base}/api/settings/llm`)).json()
  assert.ok(isRunning(first.state), `verification backend exited right after startup. Logs: ${first.state.logs}`)
  assert.equal(llm.configured, false, `verification backend must stay offline, but it reports a configured LLM: ${llm.model}`)
  // 启动时数据库已被迁移到最新版本；全新库不产生备份。用命令行入口对着验收用的那个库核对，环境与后端相同（不读 .env）。
  const cli = (command, database) => JSON.parse(execFileSync(python, ['-m', 'server.migrations', command, '--db', database], {
    cwd: root, encoding: 'utf8', env: { ...offlineEnv, CYBERTRON_ENV_FILE: envFile, CYBERTRON_DB_PATH: database },
  }))
  const assertMigrated = database => {
    const databaseStatus = cli('status', database)
    assert.equal(databaseStatus.version, databaseStatus.latest, `acceptance database was not migrated to the latest version: ${JSON.stringify(databaseStatus)}`)
    assert.deepEqual(databaseStatus.pending, [])
    assert.deepEqual(cli('backups', database).backups, [], 'a brand-new database must not produce backups')
  }
  assertMigrated(databases.offline)
  browser = await chromium.launch({ executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true, args: ['--no-sandbox'] })
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 1 })
  const offlineStage = watchPage(page)
  await page.goto(base, { waitUntil: 'networkidle' })
  await page.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  assert.match(await page.locator('.metric-grid').innerText(), /需求候选/)
  await page.screenshot({ path: path.join(output, 'overview-desktop.png'), fullPage: true })

  // Main CTA leads to the real document workflow.
  await page.getByRole('button', { name: '导入招标文件' }).click()
  await page.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  // 第一段（模型未配置）：上传区不提供模式选择，写明只做规则抽取，并给出配置说明的入口。
  assert.equal(await page.getByLabel('上传抽取模式').count(), 0, 'the upload area offered extraction modes although no model is configured')
  await page.getByText('LLM 未配置：上传后只做规则抽取').waitFor()
  assert.equal(await page.getByRole('button', { name: '查看模型配置说明' }).isEnabled(), true)
  // 这个入口带人去"模块与接入"，那里写着要配置哪些变量；看完能回文档中心。
  await page.getByRole('button', { name: '查看模型配置说明' }).click()
  await page.getByRole('heading', { name: '模块与接入', exact: true }).waitFor()
  await page.locator('.api-config').getByText('CYBERTRON_LLM_BASE_URL=').first().waitFor()
  assert.equal(await page.getByRole('button', { name: '测试当前 LLM' }).count(), 1)
  // 校验门的说明里有这一阶段新增的参数与标准号回查：模块清单的文字来自接口，下面那段说明是页面自己的。
  assert.match(await page.locator('.module-registry').innerText(), /参数与标准号回查/, 'the module list must mention the parameter and standard checks of the gate')
  assert.match(await page.locator('.architecture-note').innerText(), /参数与标准号回查/, 'the architecture note must mention the parameter and standard checks of the gate')
  // 说明里也写到这一阶段的校验门 C：符合性建议被拒收的照样留档，但永远不能被接受。
  assert.match(await page.locator('.architecture-note').innerText(), /门 C/, 'the architecture note must mention gate C')
  await page.getByRole('button', { name: '文档中心', exact: true }).click()
  await page.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  const unique = Date.now()
  // 上传只解析和入库，不选模式；抽取由规则任务在后台完成。
  const uploaded = await uploadThroughUi(page, '浏览器验收.txt', `端到端验证 ${unique}\n设备应支持远程告警。\n供应商必须提供中文测试报告。`)
  assert.deepEqual(Object.keys(uploaded).sort(), ['block_count', 'id', 'job', 'name', 'page_count', 'parser'], `upload response changed shape: ${JSON.stringify(uploaded)}`)
  assert.equal(uploaded.job.status, 'queued', 'upload must return the job it created, still queued')
  // 规则任务很快，行内徽标可能一出现就是终态：等它走到"分析完成，待评审"。
  const uploadedRow = page.locator('.document-row').filter({ hasText: '浏览器验收.txt' })
  await uploadedRow.locator('[data-job-status="needs_review"]').waitFor({ timeout: 30000 })
  assert.equal(await uploadedRow.locator('[data-job-status]').innerText(), '分析完成，待评审')
  // 规则任务常常在列表第一次刷新之前就结束了：从"已创建"走到终态的提示仍然要出现，而不是因为没看到进行中就漏掉。
  await page.getByText('「浏览器验收.txt」分析完成，候选已进入待评审').waitFor()
  const uploadedJob = await readJob(uploaded.job.id)
  assert.deepEqual([uploadedJob.status, uploadedJob.mode, uploadedJob.units_total, uploadedJob.result.requirements_created], ['needs_review', 'rules', 0, 2])
  await uploadedRow.getByRole('button', { name: '查看解析' }).click()
  await page.getByRole('dialog', { name: '文档解析详情' }).waitFor()
  await page.getByText('设备应支持远程告警。', { exact: false }).first().waitFor()
  await page.screenshot({ path: path.join(output, 'document-viewer.png'), fullPage: true })
  await page.keyboard.press('Escape')
  await page.getByRole('dialog', { name: '文档解析详情' }).waitFor({ state: 'hidden' })
  page.once('dialog', dialog => dialog.accept())
  await uploadedRow.getByRole('button', { name: '删除 浏览器验收.txt' }).click()
  await uploadedRow.waitFor({ state: 'detached' })

  // 模型未配置时的文档解析详情："开始 AI 分析"可以点击，点了不建任务而是带人去看配置说明；"用规则通道抽取"照常可用。
  const sampleRow = page.locator('.document-row').first()
  await sampleRow.getByRole('button', { name: '查看解析' }).click()
  const dialog = page.getByRole('dialog', { name: '文档解析详情' })
  await dialog.locator('.job-panel').waitFor()
  assert.equal(await dialog.getByLabel('抽取模式').count(), 0, 'the document dialog offered extraction modes although no model is configured')
  assert.match(await dialog.locator('.job-panel').innerText(), /规则通道不需要模型/)
  assert.equal(await dialog.getByRole('button', { name: '开始 AI 分析' }).isEnabled(), true)
  assert.equal(await dialog.getByRole('button', { name: '用规则通道抽取' }).isEnabled(), true)
  await assertNoFabricatedProgress(page)
  // 对话框是相对视口定位的：整页截图会把背景页面没有被遮住的部分也截进来，所以任务相关的对话框截图只截视口。
  await page.screenshot({ path: path.join(output, 'document-job-unconfigured.png') })
  const rulesCreated = page.waitForResponse(response => response.url().endsWith('/api/analysis/jobs') && response.request().method() === 'POST')
  await dialog.getByRole('button', { name: '用规则通道抽取' }).click()
  const rulesResponse = await rulesCreated
  assert.equal(rulesResponse.status(), 201, await rulesResponse.text())
  const rulesJob = await rulesResponse.json()
  assert.equal(rulesJob.mode, 'rules')
  // 文档详情里显示的是最新任务：等卡片换成刚建的这一个，再核对它的状态。
  const rulesCard = dialog.locator(`.job-card[data-job-id="${rulesJob.id}"]`)
  await rulesCard.getByRole('status', { name: '分析任务状态' }).filter({ hasText: '分析完成，待评审' }).waitFor({ timeout: 30000 })
  assert.equal((await readJob(rulesJob.id)).status, 'needs_review')
  await dialog.getByRole('button', { name: '开始 AI 分析' }).click()
  await dialog.waitFor({ state: 'hidden' })
  await page.getByRole('heading', { name: '模块与接入', exact: true }).waitFor()
  await page.getByText('未配置模型：请按模块与接入里的说明配置 .env 并重启后再开始 AI 分析').waitFor()
  assert.match(await page.locator('.provider-state').first().innerText(), /未配置模型/)
  await page.getByRole('button', { name: '文档中心', exact: true }).click()
  await page.getByRole('heading', { name: '文档中心', exact: true }).waitFor()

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

  // 符合性建议面板（模型未配置）：面板在需求抽屉里，写明建议只是建议、人工接受后才改变正式符合性；没有生成过建议时是空状态。
  // 面板里只有真实的状态和计数，没有任何百分比。
  await page.getByRole('button', { name: '需求评审', exact: true }).click()
  await page.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  await page.locator('.requirement-cell').first().click()
  const panelDrawer = page.getByRole('dialog', { name: /需求 REQ-/ })
  await panelDrawer.waitFor()
  const compliancePanel = panelDrawer.getByRole('region', { name: '符合性建议', exact: true })
  await compliancePanel.waitFor()
  // 抽屉打开后才去读详情：等空状态出现（说明详情已经读回来）再核对整块文字。
  await compliancePanel.getByText('还没有生成过符合性建议。', { exact: true }).waitFor()
  const panelText = await compliancePanel.innerText()
  assert.ok(panelText.includes('证据来自已批准的历史需求和证据条目；建议只是建议，人工接受后才改变正式符合性。'), `the compliance panel must state that a suggestion only changes compliance once a person accepts it: ${panelText}`)
  assert.doesNotMatch(panelText, /\d\s*[%％]/, `the compliance panel shows a percentage: ${panelText}`)
  // 未配置模型时按钮照样可点，但点击不发请求：抽屉是模态对话框，它先关掉自己，再把人带到"模块与接入"。
  let complianceRequests = 0
  const countComplianceRequests = request => { if (request.url().includes('/compliance-suggestions')) complianceRequests += 1 }
  page.on('request', countComplianceRequests)
  assert.equal(await compliancePanel.getByRole('button', { name: '生成符合性建议', exact: true }).isEnabled(), true, '生成符合性建议 must stay clickable without a model (it leads to the configuration notes)')
  assert.equal(await compliancePanel.getByLabel('启用 LLM 重排', { exact: true }).isChecked(), false, 'LLM 重排 must be opt-in')
  await compliancePanel.getByRole('button', { name: '生成符合性建议', exact: true }).click()
  await panelDrawer.waitFor({ state: 'hidden' })
  page.off('request', countComplianceRequests)
  assert.equal(complianceRequests, 0, '生成符合性建议 must not send any request while no model is configured')
  await page.getByRole('heading', { name: '模块与接入', exact: true }).waitFor()
  await page.getByText('未配置模型：请按模块与接入里的说明配置 .env 并重启后再生成符合性建议', { exact: true }).waitFor()
  // 模块清单里证据模型已启用，说明写明校验门 C（文字来自接口）。
  const evidenceModule = page.locator('.module-row').filter({ hasText: '证据模型与符合性建议' })
  assert.equal(await evidenceModule.count(), 1, 'the module list must have the evidence module')
  assert.equal(await evidenceModule.locator('.module-active').innerText(), '已启用', 'the evidence module must be listed as active')
  assert.match(await evidenceModule.innerText(), /校验门 C/, 'the evidence module must mention gate C')
  await page.locator('.toast').getByRole('button', { name: '关闭提示' }).click()

  // 候选评审：修改、接受、驳回。对象从接口里挑：待评审、修订版本 1、原文不含"套管"（后面的检索步骤要用到那些需求）。
  // 修改、接受、驳回、批准各用一条不同的需求；驳回的对象优先挑高风险的，这样才能在总览的"优先复核"里看到它消失。
  const shortIdOf = id => id.split('-')[0].toUpperCase()
  const requirementLabel = id => `REQ-${shortIdOf(id)}`
  const reviewButton = target => page.getByRole('button', { name: `评审需求 ${shortIdOf(target.id)}`, exact: true })
  const candidateDialog = target => page.getByRole('dialog', { name: `需求 ${requirementLabel(target.id)} 评审详情`, exact: true })
  // 在需求矩阵里打开一条需求：先用关键词把矩阵缩小到包含它的几行（矩阵按最近更新排序，保存之后行会换位置，不能按下标找）。
  const openCandidate = async target => {
    await page.getByRole('button', { name: '需求评审', exact: true }).click()
    await page.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
    await page.getByLabel('筛选需求').fill(target.original_text.slice(0, 16))
    await reviewButton(target).click()
    const drawer = candidateDialog(target)
    await drawer.waitFor()
    return drawer
  }
  const closeDrawer = async drawer => {
    await drawer.getByRole('button', { name: '关闭需求详情' }).click()
    await drawer.waitFor({ state: 'hidden' })
  }
  // 直接改接口的检查走脚本自己的 fetch，不经过页面：它们故意得到的 409 / 422 不会被算成页面的错误响应。
  const patchRequirement = (id, body) => fetch(`${base}/api/requirements/${id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  const postCandidate = (id, action, body) => fetch(`${base}/api/requirements/${id}/candidate/${action}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) })
  const matrixRow = target => page.locator('.requirement-table tbody tr').filter({ has: page.getByRole('button', { name: `评审需求 ${shortIdOf(target.id)}`, exact: true }) })
  const listed = (await getJson('/api/requirements')).items
  const freshCandidates = listed.filter(item => item.workflow_state === 'pending' && item.revision === 1 && !item.original_text.includes('套管'))
  // 修改的对象优先挑强制义务的：这样才能顺带检查"强制表达"只在勾着"强制义务"时可填。
  const editTarget = freshCandidates.find(item => item.mandatory) ?? freshCandidates[0]
  const rejectTarget = freshCandidates.find(item => item.risk === 'high' && item !== editTarget)
  const acceptTarget = freshCandidates.find(item => item.risk !== 'high' && item !== editTarget)
  const approveTarget = freshCandidates.find(item => item.risk !== 'high' && item !== editTarget && item !== acceptTarget)
  assert.ok(editTarget && rejectTarget && acceptTarget && approveTarget, `the seeded sample must provide pending candidates for the candidate review steps: ${listed.length} requirements`)
  // 需求对象带着候选的新字段；规则候选没有结构化参数和标准号。
  for (const target of [editTarget, rejectTarget, acceptTarget]) {
    assert.deepEqual([target.human_edited, target.parameters, target.standards, target.uncertainty_reason], [false, [], [], null], `${requirementLabel(target.id)} must carry the candidate fields`)
  }

  // 1. 抽屉显示的是"不确定性"而不是置信度；元数据里没有任何百分比。
  let candidateDrawer = await openCandidate(editTarget)
  const metadata = candidateDrawer.locator('.metadata-grid')
  assert.equal(await metadata.locator('span').filter({ hasText: /^不确定性$/ }).count(), 1, 'the drawer must show an 不确定性 field')
  assert.equal(await candidateDrawer.getByText(/置信度/).count(), 0, 'the drawer still shows a confidence score')
  assert.doesNotMatch(await metadata.innerText(), /\d\s*[%％]/, 'the metadata grid shows a percentage')
  await candidateDrawer.getByText('这条候选没有结构化参数或标准引用。').waitFor()

  // 2. 修改候选：改规范化需求和需求分类，保存后是修订版本 2、带"已人工修改"标记，最近一条审计是 candidate_edited。
  const taxonomy = await getJson('/api/taxonomy')
  const nextCategory = Object.keys(taxonomy.categories).find(name => name !== editTarget.category)
  const rewritten = `${editTarget.normalized_text}（人工改写）`
  await candidateDrawer.getByRole('button', { name: '修改候选' }).click()
  const candidateForm = candidateDrawer.locator('.candidate-form')
  await candidateForm.waitFor()
  assert.equal(await candidateForm.getByRole('button', { name: '保存修改' }).isDisabled(), true, '保存修改 must be disabled while nothing changed')
  // 表单八个控件的可访问名称依次是这些；风险等级的选项文字是中文名，提交的值仍是 high / medium / low。
  assert.deepEqual(
    await candidateForm.locator('label').evaluateAll(labels => labels.map(label => [...label.childNodes].filter(node => node.nodeType === 3).map(node => node.textContent.trim()).join(''))),
    ['规范化需求', '需求分类', '专业', '强制义务', '强制表达', '风险等级', '风险类型', '风险理由'],
    'the candidate form must expose its controls in this order',
  )
  const riskSelect = candidateForm.getByLabel('风险等级')
  await riskSelect.locator('option').nth(2).waitFor({ state: 'attached' }) // 标签集是异步读来的：等三个等级都在（收起的下拉里 option 不算可见，所以只等它挂上）
  assert.deepEqual(await riskSelect.locator('option').evaluateAll(options => options.map(option => [option.value, option.textContent])), [['high', '高风险'], ['medium', '需关注'], ['low', '一般']])
  assert.equal(await candidateForm.getByLabel('规范化需求').inputValue(), editTarget.normalized_text)
  // 取消"强制义务"时"强制表达"不可填，重新勾上恢复可填。
  const mandatoryBox = candidateForm.getByLabel('强制义务')
  const modalityInput = candidateForm.getByLabel('强制表达')
  assert.equal(await mandatoryBox.isChecked(), true, 'the candidate chosen for editing must be mandatory')
  assert.equal(await modalityInput.isEnabled(), true)
  await mandatoryBox.uncheck()
  assert.equal(await modalityInput.isDisabled(), true, '强制表达 must not be editable while 强制义务 is unchecked')
  await mandatoryBox.check()
  assert.equal(await modalityInput.isEnabled(), true)
  // 规范化需求清空时不能保存。
  await candidateForm.getByLabel('规范化需求').fill('')
  assert.equal(await candidateForm.getByRole('button', { name: '保存修改' }).isDisabled(), true, '保存修改 must be disabled while the normalised text is blank')
  await candidateForm.getByText('规范化需求不能为空。').waitFor()
  await candidateForm.getByLabel('规范化需求').fill(rewritten)
  await candidateForm.getByLabel('需求分类').selectOption(nextCategory)
  await page.screenshot({ path: path.join(output, 'candidate-edit.png') })
  await candidateForm.getByRole('button', { name: '保存修改' }).click()
  await page.getByText(`${requirementLabel(editTarget.id)} 已人工修改，修订版本 2`).waitFor()
  await candidateDrawer.locator('.edited-tag').waitFor()
  const edited = await getJson(`/api/requirements/${editTarget.id}`)
  assert.deepEqual([edited.requirement.human_edited, edited.requirement.revision, edited.requirement.normalized_text, edited.requirement.category, edited.audits[0].action], [true, 2, rewritten, nextCategory, 'candidate_edited'])
  assert.deepEqual(JSON.parse(edited.audits[0].detail), { normalized_text: [editTarget.normalized_text, rewritten], category: [editTarget.category, nextCategory] })
  // 关联的建议行跟着需求的工作流状态走：需求还是待评审，建议行也是 pending，没有决定时间。
  assert.deepEqual([edited.suggestion.decision, edited.suggestion.decided_at], ['pending', null])

  // 3. 矩阵的行上也带"已人工修改"标记；总览的"最近活动"用中文写出人工修改，处理链的校验门写出了参数与标准；
  //    驳回之前，高风险的候选都还在"优先复核"里。
  await closeDrawer(candidateDrawer)
  assert.equal(await matrixRow(editTarget).locator('.edited-tag').innerText(), '已人工修改', 'the matrix row must mark a candidate that was edited by hand')
  await page.getByRole('button', { name: '工作台总览', exact: true }).click()
  await page.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  assert.match(await page.locator('.pipeline').innerText(), /引文 · 数值 · 参数与标准 · 标签/, 'the overview pipeline must mention the parameter and standard checks of the gate')
  const candidateActivity = await page.locator('.activity-list').innerText()
  for (const expected of ['候选已人工修改', '规范化需求：已修改', `需求分类：${editTarget.category} → ${nextCategory}`]) {
    assert.ok(candidateActivity.includes(expected), `the overview audit trail does not mention "${expected}" after the edit: ${candidateActivity}`)
  }
  assert.equal(await page.locator('.risk-list .risk-item').filter({ hasText: rejectTarget.original_text.slice(0, 16) }).count(), 1, 'the high-risk candidate used for rejection must be in the review queue before it is rejected')

  // 4. 接受候选：状态变成"评审中"，"接受候选"不可再点，最近一条审计是 candidate_accepted。
  candidateDrawer = await openCandidate(acceptTarget)
  await candidateDrawer.getByRole('button', { name: '接受候选' }).click()
  await page.getByText(`${requirementLabel(acceptTarget.id)} 已接受，进入评审（修订版本 2）`).waitFor()
  await candidateDrawer.locator('.drawer-badges .status-in_review').waitFor()
  assert.equal(await candidateDrawer.locator('.drawer-badges .status-in_review').innerText(), '评审中')
  assert.equal(await candidateDrawer.getByRole('button', { name: '接受候选' }).isDisabled(), true, '接受候选 must be disabled once the candidate is accepted')
  const accepted = await getJson(`/api/requirements/${acceptTarget.id}`)
  assert.deepEqual([accepted.requirement.workflow_state, accepted.requirement.needs_review, accepted.requirement.revision, accepted.audits[0].action], ['in_review', false, 2, 'candidate_accepted'])
  assert.deepEqual([accepted.suggestion.decision, accepted.suggestion.decided_at === null], ['accepted', false])

  // 5. 驳回候选：原因为空时"确认驳回"不可点；填了原因确认后抽屉关闭，这条从默认矩阵里消失，勾"显示已驳回"才出现。
  await closeDrawer(candidateDrawer)
  candidateDrawer = await openCandidate(rejectTarget)
  await candidateDrawer.getByRole('button', { name: '驳回候选' }).click()
  const rejectBox = candidateDrawer.locator('.reject-box')
  await rejectBox.waitFor()
  assert.equal(await rejectBox.getByRole('button', { name: '确认驳回' }).isDisabled(), true, '确认驳回 must be disabled while the reason is empty')
  await rejectBox.getByLabel('驳回原因').fill('   ')
  assert.equal(await rejectBox.getByRole('button', { name: '确认驳回' }).isDisabled(), true, '确认驳回 must be disabled while the reason is blank')
  const rejectionReason = '原文表述有歧义，澄清后再评审。'
  await rejectBox.getByLabel('驳回原因').fill(rejectionReason)
  await rejectBox.getByRole('button', { name: '确认驳回' }).click()
  // 抽屉关闭之后提示照样给出（先刷新列表、再关抽屉），写的是这条需求已驳回。
  await page.locator('.toast').getByText(`${requirementLabel(rejectTarget.id)} 已驳回`, { exact: true }).waitFor()
  await candidateDrawer.waitFor({ state: 'hidden' })
  assert.equal(await matrixRow(rejectTarget).count(), 0, 'a rejected candidate is still listed in the default matrix')
  const rejectedCount = (await getJson('/api/requirements')).items.filter(item => item.workflow_state === 'rejected').length
  assert.equal(rejectedCount, 1)
  const showRejectedLabel = page.locator('.checkbox-field').filter({ hasText: '显示已驳回' })
  assert.equal(await showRejectedLabel.locator('.count-label').innerText(), String(rejectedCount), 'the 显示已驳回 checkbox must carry the real number of rejected candidates')
  const showRejected = page.getByLabel('显示已驳回')
  await showRejected.check()
  await matrixRow(rejectTarget).waitFor()
  await showRejected.uncheck()
  await matrixRow(rejectTarget).waitFor({ state: 'detached' })

  // 6. 刚驳回的是高风险候选：总览的"优先复核"里不再出现它。
  await page.getByRole('button', { name: '工作台总览', exact: true }).click()
  await page.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  assert.equal(await page.locator('.risk-list .risk-item').filter({ hasText: rejectTarget.original_text.slice(0, 16) }).count(), 0, 'the overview review queue still lists the rejected candidate')
  // "最近活动"里接受和驳回都写成中文摘要：接受写"进入评审"，驳回带原因。
  const decisionActivity = await page.locator('.activity-list').innerText()
  for (const expected of ['候选已接受，进入评审', `候选已驳回 · 原因：${rejectionReason}`]) {
    assert.ok(decisionActivity.includes(expected), `the overview audit trail does not mention "${expected}": ${decisionActivity}`)
  }

  // 7. 接口层（不经页面）：驳回必须走驳回操作，已批准的需求不能改候选字段，没声明的字段被拒绝。
  const directReject = await patchRequirement(approveTarget.id, { workflow_state: 'rejected' })
  assert.deepEqual([directReject.status, (await directReject.json()).detail], [422, '驳回候选必须填写原因：请使用驳回操作'], 'PATCH must not turn a candidate into rejected without the reject operation')
  const unknownField = await patchRequirement(approveTarget.id, { block_ids: [] })
  // 请求体没通过请求模型的校验时，422 的 detail 是数组（位置在 body 下的哪个字段、为什么）。界面把它写成"请求内容不合法：字段：原因"。
  const unknownFieldBody = await unknownField.json()
  assert.deepEqual([unknownField.status, Array.isArray(unknownFieldBody.detail), unknownFieldBody.detail[0]?.loc, unknownFieldBody.detail[0]?.type], [422, true, ['body', 'block_ids'], 'extra_forbidden'], 'PATCH must reject fields that are not part of the request model')
  const refused = await getJson(`/api/requirements/${approveTarget.id}`)
  assert.deepEqual([refused.requirement.workflow_state, refused.requirement.revision], ['pending', 1], 'a refused PATCH must not change anything')
  const blankReason = await postCandidate(approveTarget.id, 'reject', { reason: '   ' })
  assert.deepEqual([blankReason.status, (await blankReason.json()).detail], [422, '驳回候选必须填写原因'])
  const noBody = await postCandidate(approveTarget.id, 'accept')
  assert.equal(noBody.status, 422, 'accepting a candidate without a JSON body must be refused')
  const approvedResponse = await patchRequirement(approveTarget.id, { compliance_status: 'met', workflow_state: 'approved' })
  const approvedBody = await approvedResponse.text() // fetch 的响应体只能读一次
  assert.equal(approvedResponse.status, 200, approvedBody)
  assert.equal(JSON.parse(approvedBody).requirement.workflow_state, 'approved')
  const locked = await patchRequirement(approveTarget.id, { category: nextCategory })
  assert.deepEqual([locked.status, (await locked.json()).detail], [409, '需求已批准，不能修改候选内容：请先把工作流状态改回评审中'], 'an approved requirement must refuse candidate edits')
  const ownerOnly = await patchRequirement(approveTarget.id, { owner: '接口验收' })
  assert.equal(ownerOnly.status, 200, await ownerOnly.text())
  const afterOwner = await getJson(`/api/requirements/${approveTarget.id}`)
  assert.deepEqual([afterOwner.requirement.owner, afterOwner.requirement.category, afterOwner.requirement.human_edited, afterOwner.requirement.revision, afterOwner.suggestion.decision], ['接口验收', approveTarget.category, false, 3, 'accepted'])
  const rejectApproved = await postCandidate(approveTarget.id, 'reject', { reason: '已批准的需求不能驳回' })
  assert.deepEqual([rejectApproved.status, (await rejectApproved.json()).detail], [409, '需求已批准，不能驳回：请先把工作流状态改回评审中'])
  assert.equal((await postCandidate(approveTarget.id, 'accept', {})).status, 409, 'accepting an already approved candidate must be refused')

  // 8. 已批准的那条："修改候选"不可点并写明原因；评审字段（例如负责人）照常可改。
  //    批准和改负责人是上面脚本直接改接口做的，页面手里的需求还是旧状态：重新加载页面再打开它。
  await page.reload()
  await page.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  candidateDrawer = await openCandidate(approveTarget)
  assert.equal(await candidateDrawer.getByRole('button', { name: '修改候选' }).isDisabled(), true, '修改候选 must be disabled for an approved requirement')
  assert.equal(await candidateDrawer.getByRole('button', { name: '驳回候选' }).isDisabled(), true, '驳回候选 must be disabled for an approved requirement')
  assert.ok((await candidateDrawer.locator('.candidate-actions').innerText()).includes('已批准的需求不能修改候选内容'), 'the drawer must explain why an approved candidate cannot be edited')
  assert.equal(await candidateDrawer.getByLabel('负责人').inputValue(), '接口验收')
  assert.equal(await candidateDrawer.getByLabel('负责人').isEnabled(), true, 'review fields must stay editable on an approved requirement')
  await closeDrawer(candidateDrawer)

  // 9. 已驳回的那条：抽屉顶部写明"已驳回 · 原因"，工作流下拉里"已驳回"只照实显示、不能再选；
  //    评审表单把状态改回待评审之后，建议行回到 pending、决定时间清空（接受和驳回可以往返）。
  await page.getByRole('button', { name: '需求评审', exact: true }).click()
  await page.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  await page.getByLabel('筛选需求').fill(rejectTarget.original_text.slice(0, 16))
  assert.equal(await matrixRow(rejectTarget).count(), 0)
  await showRejected.check()
  await reviewButton(rejectTarget).click()
  candidateDrawer = candidateDialog(rejectTarget)
  await candidateDrawer.locator('.reject-banner').filter({ hasText: `已驳回 · 原因：${rejectionReason}` }).waitFor()
  const workflowSelect = candidateDrawer.getByLabel('工作流状态')
  assert.equal(await workflowSelect.inputValue(), 'rejected')
  assert.equal(await workflowSelect.locator('option').filter({ hasText: /^已驳回$/ }).isDisabled(), true, 'the workflow select must not offer 已驳回 as a choice')
  await workflowSelect.selectOption('pending')
  assert.equal(await workflowSelect.locator('option').filter({ hasText: '已驳回' }).count(), 0)
  await candidateDrawer.getByRole('button', { name: '保存评审' }).click()
  await page.getByText(`${requirementLabel(rejectTarget.id)} 已保存，修订版本 3`).waitFor()
  const restored = await getJson(`/api/requirements/${rejectTarget.id}`)
  assert.deepEqual([restored.requirement.workflow_state, restored.requirement.revision, restored.suggestion.decision, restored.suggestion.decided_at], ['pending', 3, 'pending', null])
  await closeDrawer(candidateDrawer)
  await showRejected.uncheck()
  await matrixRow(rejectTarget).waitFor() // 改回待评审之后，它重新出现在默认矩阵里
  await page.getByLabel('筛选需求').fill('')
  console.log('PASS: candidate review: the module registry and the architecture note mention 参数与标准号回查; the overview pipeline names the gate checks')
  console.log('PASS: candidate review: the drawer shows 不确定性 (no confidence score, no percentage); 修改候选 lists its eight controls in order (风险等级 in Chinese), locks 强制表达 while 强制义务 is unchecked, refuses a blank normalised text and saves normalised text and category as revision 2 with a candidate_edited audit and 已人工修改 on the drawer and the matrix row; the overview audit trail names the edit in Chinese')
  console.log('PASS: candidate review: 接受候选 moves the candidate to 评审中 (candidate_accepted); 驳回候选 needs a reason, closes the drawer with its notice and hides the row until 显示已驳回 is checked; the overview review queue drops it and the audit trail names the acceptance and the rejection in Chinese')
  console.log('PASS: candidate review: the API refuses a direct PATCH to rejected (422), unknown fields (422 with the field and the reason in an array), a blank rejection reason (422), an accept without body (422) and candidate edits or rejection on an approved requirement (409); owner-only PATCH on it is 200')
  console.log('PASS: candidate review: an approved requirement shows the locked candidate actions; a rejected one shows 已驳回 · 原因, cannot re-select 已驳回, and returns to pending with its suggestion in sync when the review form saves it back')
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
    similarDrawer.getByRole('button', { name: '检索相似需求' }).click(),
  ])
  await page.locator('.search-result').first().waitFor()

  // LLM 重排（模型未配置）：有结果之后才有这个按钮。点了不发请求，而是提示要配置模型并带人去"模块与接入"（检索页不是模态，不需要先关掉什么）。
  const rerankButton = page.getByRole('button', { name: 'LLM 重排', exact: true })
  await rerankButton.waitFor()
  assert.equal(await rerankButton.isEnabled(), true, 'LLM 重排 must be clickable once there are results, even without a model')
  let searchRequests = 0
  const countSearchRequests = request => { if (request.url().endsWith('/api/search') && request.method() === 'POST') searchRequests += 1 }
  page.on('request', countSearchRequests)
  await rerankButton.click()
  await page.getByRole('heading', { name: '模块与接入', exact: true }).waitFor()
  page.off('request', countSearchRequests)
  assert.equal(searchRequests, 0, 'LLM 重排 must not send any /api/search request while no model is configured')
  await page.getByText('未配置模型：请按模块与接入里的说明配置 .env 并重启后再使用 LLM 重排', { exact: true }).waitFor()
  await page.locator('.toast').getByRole('button', { name: '关闭提示' }).click()

  // Embedding test and atomic reindex invoke the active provider.
  await page.getByRole('button', { name: '模块与接入', exact: true }).click()
  await page.getByRole('button', { name: '测试当前 Embedding' }).click()
  await page.getByText('真实向量返回成功', { exact: true }).waitFor()
  assert.match(await page.locator('.test-success').first().innerText(), /256 维/)
  page.once('dialog', dialog => dialog.accept())
  await page.getByRole('button', { name: '重建当前模型索引' }).click()
  await page.getByText(/已使用 local-hash-v1 重建 \d+ 条需求的索引/).waitFor()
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
  await assertNoPageOverflow(page, 'Mobile overview')
  await page.getByRole('button', { name: '打开导航' }).click()
  await page.locator('.mobile-sidebar').getByRole('button', { name: '需求评审' }).click()
  await page.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  await page.screenshot({ path: path.join(output, 'requirements-mobile.png'), fullPage: true })
  await assertNoPageOverflow(page, 'Mobile requirements')
  // 手机宽度下的候选修改表单：长文本换行，页面和抽屉都不横向溢出。
  await page.getByLabel('筛选需求').fill(editTarget.original_text.slice(0, 16))
  await reviewButton(editTarget).click()
  const mobileDrawer = candidateDialog(editTarget)
  await mobileDrawer.getByRole('button', { name: '修改候选' }).click()
  await mobileDrawer.locator('.candidate-form').waitFor()
  await assertNoPageOverflow(page, 'Mobile requirement drawer with the candidate form')
  assert.equal(await mobileDrawer.locator('.drawer-scroll').evaluate(element => element.scrollWidth <= element.clientWidth), true, 'the candidate form makes the drawer overflow horizontally on a phone')
  await page.screenshot({ path: path.join(output, 'candidate-edit-mobile.png') })
  await closeDrawer(mobileDrawer)
  await page.getByLabel('筛选需求').fill('')
  // 手机宽度下的文档中心：上传区上方的说明行和行内任务徽标都不能把页面撑宽。
  await page.getByRole('button', { name: '打开导航' }).click()
  await page.locator('.mobile-sidebar').getByRole('button', { name: '文档中心' }).click()
  await page.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  await page.locator('.document-row').first().locator('[data-job-status]').waitFor()
  await page.screenshot({ path: path.join(output, 'documents-mobile.png'), fullPage: true })
  await assertNoPageOverflow(page, 'Mobile documents')
  await assertNoFabricatedProgress(page)

  assertClean(offlineStage, 'Stage 1 (no model)')
  console.log('PASS: overview, upload, parse, source viewer, delete, review guard, save, audit revision, search, drawer, embedding test')
  console.log('PASS: desktop 1440px and mobile 375px; no full-page horizontal overflow')
  console.log('PASS: database migrated to the latest version at startup; no backups for a brand-new database')
  console.log('PASS: offline upload only parses and stores; the row badge reaches 分析完成，待评审 through a rules job; no extraction-mode selector while no model is configured')
  console.log('PASS: 开始 AI 分析 leads to the configuration notes instead of creating a job; 用规则通道抽取 works; no percentage or progressbar anywhere')

  // 进入第二段之前先关掉页面和第一个后端：页面开着时后端停掉，它的轮询会因连接被拒绝在控制台留下错误，而每一段都要求控制台零错误。
  await page.close()
  await stopChild(first.child)
  await waitPortFree(port, 'verification backend')

  // 第二段（假模型）：脚本自己拉起 tests/fake_llm_server.py，后端的模型地址指向它。全程不读 .env，也不会调用真实模型。
  const fakePort = await freePort()
  const fakeBase = `http://127.0.0.1:${fakePort}/v1`
  const failMarker = 'FAILME-7F3A'
  const fakeState = track(spawn(python, ['tests/fake_llm_server.py', '--port', String(fakePort), '--delay-ms', '1200', '--fail-substring', failMarker], {
    cwd: root, env: { ...offlineEnv }, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true,
  }))
  // 等假服务对一次普通请求（不含文档片段）返回 200。
  let fakeReady = false
  for (let attempt = 0; attempt < 80 && isRunning(fakeState); attempt += 1) {
    try {
      const probe = await fetch(`${fakeBase}/chat/completions`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ model: 'fake-chat', messages: [{ role: 'user', content: '连通性探测' }] }),
      })
      if (probe.ok) { fakeReady = true; break }
    } catch { /* the fake service is still starting */ }
    await sleep(250)
  }
  assert.ok(fakeReady && isRunning(fakeState), `fake LLM service did not start (exit: ${JSON.stringify(fakeState.exit)}, error: ${fakeState.error}). Logs:\n${fakeState.logs}`)
  // 第二个后端用另一个全新数据库；NO_PROXY 让后端直连本机回环地址上的假服务，不经过任何代理。
  const fakeBackendEnv = {
    ...backendEnv(databases.fakeLlm), CYBERTRON_LLM_BASE_URL: fakeBase, CYBERTRON_LLM_MODEL: 'fake-chat', CYBERTRON_LLM_RETRIES: '0', CYBERTRON_LLM_UNIT_CHARS: '600',
    NO_PROXY: '127.0.0.1,localhost',
  }
  const second = await startBackend({ python, cwd: root, port, env: fakeBackendEnv })
  children.push(second.child)
  logs.push(second.state)
  assert.ok(isRunning(second.state), `verification backend exited right after startup. Logs: ${second.state.logs}`)
  const fakeLlm = await getJson('/api/settings/llm')
  // 证明这一段调用的不是真实模型：模型名和地址都是脚本自己的假服务。
  assert.equal(fakeLlm.configured, true, `the second backend did not pick up the fake model: ${JSON.stringify(fakeLlm)}`)
  assert.equal(fakeLlm.model, 'fake-chat')
  assert.equal(fakeLlm.base_url, fakeBase)
  assertMigrated(databases.fakeLlm)

  const page2 = await browser.newPage({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 1 })
  const fakeStage = watchPage(page2)
  // 这一段里页面只要有任务在进行就每 1.5 秒轮询一次，所以页面跳转不用 networkidle（永远等不到空闲），靠等标题出现来判断就绪。
  await page2.goto(base)
  await page2.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  await page2.getByRole('button', { name: '导入招标文件' }).click()
  await page2.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  assert.equal(await page2.getByLabel('上传抽取模式').count(), 1, 'the upload area must offer extraction modes once a model is configured')
  // 第二段里有好几个页面要用同一套操作，按页面各生成一份。
  const pageTools = page => {
    const openDocuments = async () => {
      await page.setViewportSize({ width: 1440, height: 1000 })
      await page.getByRole('button', { name: '文档中心', exact: true }).click()
      await page.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
    }
    const rowOf = name => page.locator('.document-row').filter({ hasText: name })
    // 总览的"最近活动"只显示最新 6 条审计：读的时候先回总览，读完再回文档中心。
    const readActivity = async screenshot => {
      await page.getByRole('button', { name: '工作台总览', exact: true }).click()
      await page.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
      const text = await page.locator('.activity-list').innerText()
      if (screenshot) await page.screenshot({ path: path.join(output, screenshot), fullPage: true })
      await openDocuments()
      return text
    }
    const openDetail = async row => {
      await row.getByRole('button', { name: '查看解析' }).click()
      const detail = page.getByRole('dialog', { name: '文档解析详情' })
      await detail.locator('.job-panel').waitFor()
      return detail
    }
    const closeDetail = async detail => {
      await page.keyboard.press('Escape')
      await detail.waitFor({ state: 'hidden' })
    }
    return { openDocuments, rowOf, readActivity, openDetail, closeDetail }
  }
  const { openDocuments, rowOf, readActivity, openDetail, closeDetail } = pageTools(page2)

  // A. hybrid 上传多单元文档：任务状态区显示真实的单元计数，与接口报告的一致，最后走到"分析完成，待评审"。
  const multiName = '浏览器验收-多单元.txt'
  const multi = await uploadThroughUi(page2, multiName, [
    '多单元验收文档，以下各行都是独立的技术要求，用于观察分析任务的真实进度。',
    requirementLines(80, '多单元验收'),
    // 假模型故意漏抽含"质保期"的句子：规则安全网应把它作为"需复核"候选补进来。
    '质保验收：供应商应提供不少于 36 个月的质保期，并在质保期内免费更换有缺陷的部件。',
  ].join('\n'), 'hybrid')
  assert.deepEqual([multi.job.mode, multi.job.status], ['hybrid', 'queued'])
  assert.ok(multi.job.units_total >= 5, `the multi-unit document should plan at least 5 units, got ${multi.job.units_total}`)
  // 一边等界面出现进度，一边按固定节奏读接口：界面显示的 (x, y) 必须是接口报告过的真实计数。
  const reported = new Set()
  const sampler = setInterval(() => { readJob(multi.job.id).then(job => reported.add(`${job.units_done}/${job.units_total}`), () => undefined) }, 200)
  const multiRow = rowOf(multiName)
  await multiRow.locator('[data-job-status]').waitFor()
  let detail = await openDetail(multiRow)
  const jobStatus = detail.getByRole('status', { name: '分析任务状态' })
  await jobStatus.filter({ hasText: /已处理 [1-9]\d* \/ \d+ 单元/ }).waitFor({ timeout: 90000 })
  const shown = /已处理 (\d+) \/ (\d+) 单元/.exec(await jobStatus.innerText())
  assert.equal(Number(shown[2]), multi.job.units_total, 'the total shown in the job card differs from the planned unit count')
  assert.ok(reported.has(`${shown[1]}/${shown[2]}`), `the job card showed ${shown[1]}/${shown[2]}, which GET /api/analysis/jobs/{id} never reported (saw: ${[...reported].join(', ')})`)
  // 文档行里的徽标是同一份计数的另一种写法（进行中 · x/y 单元），总数相同；它由列表轮询刷新，所以要等它刷新到。
  const multiBadge = multiRow.locator('[data-job-status]').filter({ hasText: /^(进行中|校验并写入) · \d+\/\d+ 单元$/ })
  await multiBadge.waitFor({ timeout: 30000 })
  assert.equal(Number(/\/(\d+) 单元$/.exec(await multiBadge.innerText())[1]), multi.job.units_total)
  assert.match(await detail.locator('.job-meta').innerText(), /模型 fake-chat/)
  await page2.screenshot({ path: path.join(output, 'document-job-running.png') })
  await jobStatus.filter({ hasText: '分析完成，待评审' }).waitFor({ timeout: 120000 })
  clearInterval(sampler)
  const multiJob = await waitJob(multi.job.id, ['needs_review'])
  assert.deepEqual([multiJob.units_done, multiJob.units_total, multiJob.run_id === null, multiJob.result.needs_review], [multiJob.units_total, multiJob.units_total, false, 1])
  assert.equal(multiJob.result.requirements_created, 81)
  assert.equal(await jobStatus.innerText(), `分析完成，待评审 · 已处理 ${multiJob.units_total} / ${multiJob.units_total} 单元`)
  // 文档解析详情的运行面板显示这次运行用的模型。
  assert.match(await detail.locator('.run-panel .quiet-label').innerText(), /fake-chat/)
  await page2.screenshot({ path: path.join(output, 'document-job-done.png') })
  await closeDetail(detail)
  await multiRow.locator('[data-job-status="needs_review"]').waitFor()
  // 评审矩阵里出现 LLM 来源的候选和"需复核"的候选。
  const multiRequirements = (await getJson('/api/requirements')).items.filter(item => item.document_id === multi.id)
  assert.deepEqual([multiRequirements.filter(item => item.source === 'llm').length, multiRequirements.filter(item => item.needs_review).length], [80, 1])
  assert.ok(multiRequirements.filter(item => item.needs_review).every(item => item.source === 'rules'))
  await page2.getByRole('button', { name: '需求评审', exact: true }).click()
  await page2.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  assert.ok(await page2.locator('.source-tag.llm').count() > 0, 'no LLM-sourced candidate is visible in the review matrix')
  assert.ok(await page2.locator('.review-tag').count() > 0, 'no 需复核 candidate is visible in the review matrix')
  await page2.screenshot({ path: path.join(output, 'requirements-with-llm.png'), fullPage: true })
  await openDocuments()
  console.log('PASS: fake LLM: a hybrid job shows real unit counts that match GET /api/analysis/jobs/{id}, then reaches 分析完成，待评审')
  console.log('PASS: fake LLM: LLM-sourced and 需复核 candidates appear in the review matrix; the run panel shows model fake-chat')

  // B. 任务进行中取消：先看到"正在取消"，再看到"已取消"；取消之后没有需求候选，也没有抽取运行。
  const cancelName = '浏览器验收-取消.txt'
  const cancelDoc = await uploadThroughUi(page2, cancelName, ['取消验收文档，以下各行都是独立的技术要求。', requirementLines(96, '取消验收')].join('\n'), 'hybrid')
  const cancelRow = rowOf(cancelName)
  await cancelRow.locator('[data-job-status]').waitFor()
  detail = await openDetail(cancelRow)
  const cancelStatus = detail.getByRole('status', { name: '分析任务状态' })
  await cancelStatus.filter({ hasText: /进行中 · 已处理 [1-9]\d* \/ \d+ 单元/ }).waitFor({ timeout: 90000 })
  // 同一文档、同一模式重复提交：后端不新建，返回 200 和已有的那个任务；界面提示"已有进行中的任务"，不是一个错误。
  const duplicate = page2.waitForResponse(response => response.url().endsWith('/api/analysis/jobs') && response.request().method() === 'POST')
  await detail.getByRole('button', { name: '开始 AI 分析' }).click()
  const duplicateResponse = await duplicate
  assert.equal(duplicateResponse.status(), 200, `a duplicate submission must return the existing job with status 200, got ${duplicateResponse.status()}`)
  assert.equal((await duplicateResponse.json()).id, cancelDoc.job.id, 'a duplicate submission must return the job that is already running')
  await detail.getByText('该文档已有进行中的分析任务').waitFor()
  // 等刚处理完一个单元再点：正在进行的这一次调用还要一会儿才返回，"正在取消"来得及被看到。
  const unitsSoFar = Number(/已处理 (\d+) \//.exec(await cancelStatus.innerText())[1])
  await cancelStatus.filter({ hasText: new RegExp(`已处理 ${unitsSoFar + 1} /`) }).waitFor({ timeout: 30000 })
  const cancelSent = page2.waitForResponse(response => response.url().endsWith(`/api/analysis/jobs/${cancelDoc.job.id}/cancel`) && response.request().method() === 'POST')
  await detail.getByRole('button', { name: '取消分析' }).click()
  const cancelResponse = await cancelSent
  assert.equal(cancelResponse.status(), 200, await cancelResponse.text())
  assert.equal((await cancelResponse.json()).cancel_requested, true)
  await cancelStatus.filter({ hasText: '正在取消' }).waitFor({ timeout: 10000 })
  assert.equal(await detail.getByRole('button', { name: '正在取消' }).isDisabled(), true)
  await page2.screenshot({ path: path.join(output, 'document-job-cancelling.png') })
  await cancelStatus.filter({ hasText: /^已取消/ }).waitFor({ timeout: 60000 })
  await closeDetail(detail)
  await cancelRow.locator('[data-job-status="cancelled"]').waitFor()
  assert.equal(await cancelRow.locator('[data-job-status]').innerText(), '已取消')
  const cancelled = await readJob(cancelDoc.job.id)
  assert.deepEqual([cancelled.status, cancelled.cancel_requested, cancelled.run_id, cancelled.result], ['cancelled', true, null, null])
  const cancelDetail = await getJson(`/api/documents/${cancelDoc.id}`)
  assert.deepEqual([cancelDetail.requirement_count, cancelDetail.requirements.length, cancelDetail.runs.length], [0, 0, 0])
  assert.deepEqual(await getJson(`/api/documents/${cancelDoc.id}/runs`), { items: [] })
  console.log('PASS: fake LLM: cancelling a running job shows 正在取消 then 已取消; the document has no candidates and no extraction run')
  console.log('PASS: fake LLM: submitting the same mode again while it runs returns 200 and the existing job; the dialog says 该文档已有进行中的分析任务')

  // 文档行里的"取消分析"按钮走同一个取消接口：徽标同样先变"正在取消"、再变"已取消"，按钮在请求取消后消失。
  const rowCancelName = '浏览器验收-行内取消.txt'
  const rowCancelDoc = await uploadThroughUi(page2, rowCancelName, ['行内取消验收文档，以下各行都是独立的技术要求。', requirementLines(64, '行内取消验收')].join('\n'), 'hybrid')
  const rowCancelRow = rowOf(rowCancelName)
  const rowCancelBadge = rowCancelRow.locator('[data-job-status]')
  await rowCancelBadge.filter({ hasText: /^(进行中|校验并写入) · [1-9]\d*\/\d+ 单元$/ }).waitFor({ timeout: 60000 })
  const rowCancelSent = page2.waitForResponse(response => response.url().endsWith(`/api/analysis/jobs/${rowCancelDoc.job.id}/cancel`) && response.request().method() === 'POST')
  await rowCancelRow.getByRole('button', { name: '取消分析' }).click()
  assert.equal((await rowCancelSent).status(), 200)
  await rowCancelBadge.filter({ hasText: '正在取消' }).waitFor({ timeout: 10000 })
  assert.equal(await rowCancelRow.getByRole('button', { name: '取消分析' }).count(), 0, 'the row must not offer cancellation again once it was requested')
  await rowCancelRow.locator('[data-job-status="cancelled"]').waitFor({ timeout: 60000 })
  assert.equal(await rowCancelBadge.innerText(), '已取消')
  await page2.getByText('「浏览器验收-行内取消.txt」的分析任务已取消').waitFor()
  const rowCancelled = await readJob(rowCancelDoc.job.id)
  assert.deepEqual([rowCancelled.status, rowCancelled.cancel_requested, rowCancelled.run_id], ['cancelled', true, null])
  assert.deepEqual([0, 0, 0], [
    (await getJson(`/api/documents/${rowCancelDoc.id}`)).requirements.length,
    (await getJson(`/api/documents/${rowCancelDoc.id}/runs`)).items.length,
    await rowCancelRow.getByRole('button', { name: '取消分析' }).count(),
  ])
  console.log('PASS: fake LLM: the row-level 取消分析 button cancels a running job the same way (正在取消 → 已取消)')
  // 取消的审计在总览的"最近活动"里是中文摘要（此时最新 6 条正好是两次取消和它们之前的完成事件）。
  const cancelledActivity = await readActivity()
  for (const expected of ['分析任务已取消', '用户取消']) {
    assert.ok(cancelledActivity.includes(expected), `the overview audit trail does not mention "${expected}": ${cancelledActivity}`)
  }

  // C. 模型调用失败：状态是"分析失败"并显示原因；没有规则候选冒充模型结果；"改用规则通道"是另一次显式选择。
  const failName = '浏览器验收-失败.txt'
  const failing = await uploadThroughUi(page2, failName, [
    '失败验收文档，这一份用来验证模型调用失败时不会退回规则通道。',
    `${failMarker} 这一行是模型调用失败标记，本身不含任何技术要求。`,
    requirementLines(5, '失败验收'),
  ].join('\n'), 'hybrid')
  assert.equal(failing.job.units_total, 1, 'the failing document should fit into a single unit')
  const failed = await waitJob(failing.job.id, ['failed'])
  assert.deepEqual([failed.error_code, failed.run_id, failed.result, failed.mode], ['llm_call_failed', null, null, 'hybrid'])
  const failRow = rowOf(failName)
  await failRow.locator('[data-job-status="failed"]').waitFor()
  assert.equal(await failRow.locator('[data-job-status]').innerText(), '分析失败')
  await page2.getByText('「浏览器验收-失败.txt」分析失败，请打开文档解析详情查看原因').waitFor()
  // 这份文档里有 5 句规则通道能命中的话：退回规则通道的话这里就不会是 0。
  const failedDetail = await getJson(`/api/documents/${failing.id}`)
  assert.deepEqual([failedDetail.requirement_count, failedDetail.requirements.length, failedDetail.runs.length], [0, 0, 0])
  detail = await openDetail(failRow)
  const failStatus = detail.getByRole('status', { name: '分析任务状态' })
  // 失败的任务同样只显示真实的计数：卡片上的 x / y 必须等于接口里的 units_done / units_total。
  const failShown = /^分析失败 · 已处理 (\d+) \/ (\d+) 单元$/.exec(await failStatus.innerText())
  assert.ok(failShown, `the failed job card does not show status and counts: ${await failStatus.innerText()}`)
  assert.deepEqual(failShown.slice(1).map(Number), [failed.units_done, failed.units_total])
  assert.match(await detail.locator('.job-card .inline-error').innerText(), /第 1 个单元调用失败/)
  assert.match(await detail.locator('.job-card .inline-error').innerText(), /模型服务返回 500/)
  assert.equal(await detail.getByRole('button', { name: '重试' }).isEnabled(), true)
  await page2.screenshot({ path: path.join(output, 'document-job-failed.png') })
  const switched = page2.waitForResponse(response => response.url().endsWith('/api/analysis/jobs') && response.request().method() === 'POST')
  await detail.getByRole('button', { name: '改用规则通道' }).click()
  const switchedResponse = await switched
  assert.equal(switchedResponse.status(), 201, await switchedResponse.text())
  const switchedJob = await switchedResponse.json()
  assert.deepEqual([switchedJob.mode, switchedJob.status, switchedJob.retry_of_job_id, switchedJob.model], ['rules', 'queued', failing.job.id, null])
  await detail.locator(`.job-card[data-job-id="${switchedJob.id}"]`).getByRole('status', { name: '分析任务状态' }).filter({ hasText: '分析完成，待评审' }).waitFor({ timeout: 30000 })
  assert.equal((await waitJob(switchedJob.id, ['needs_review'])).mode, 'rules')
  await closeDetail(detail)
  await failRow.locator('[data-job-status="needs_review"]').waitFor()
  const afterRules = (await getJson(`/api/documents/${failing.id}`)).requirements
  assert.equal(afterRules.length, 5)
  assert.ok(afterRules.every(item => item.source === 'rules' && !item.needs_review), 'candidates after switching to the rule channel must all come from rules')
  console.log('PASS: fake LLM: a failing unit makes the job 分析失败 with the reason shown and 0 candidates (no rule fallback); 改用规则通道 then reaches 分析完成，待评审 with rule-only candidates')

  // D. 任务进行中重启后端：任务被标成"已中断"，不会自动续跑。
  const restartName = '浏览器验收-重启.txt'
  const restart = await uploadThroughUi(page2, restartName, ['重启验收文档，以下各行都是独立的技术要求。', requirementLines(96, '重启验收')].join('\n'), 'hybrid')
  await waitJob(restart.job.id, ['running'], job => job.units_done >= 2)
  // 另开一个页面故意留在文档中心，全程不手动刷新：后端停掉期间它的轮询会失败，恢复之后要靠自己的轮询续上。
  // 这期间的连接失败会被浏览器记成控制台错误，所以这个页面单独记录，并且只允许出现"本机接口连接失败"这一类。
  const outagePage = await browser.newPage({ viewport: { width: 1440, height: 1000 } })
  const outageErrors = []
  outagePage.on('console', message => { if (message.type() === 'error') outageErrors.push({ text: message.text(), url: message.location().url }) })
  outagePage.on('pageerror', error => outageErrors.push({ text: error.message, url: '' }))
  await outagePage.goto(base)
  await outagePage.getByRole('button', { name: '文档中心', exact: true }).click()
  await outagePage.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  const outageRow = outagePage.locator('.document-row').filter({ hasText: restartName })
  await outageRow.locator('[data-job-status]').filter({ hasText: /^(进行中|校验并写入) · [1-9]\d*\/\d+ 单元$/ }).waitFor({ timeout: 60000 })
  // 主页面先离开应用，它那一份"控制台零错误"不受这次故意停机影响。只结束脚本自己拉起的这一个后端。
  await page2.goto('about:blank')
  await stopChild(second.child)
  await waitPortFree(port, 'verification backend')
  // 停机期间：留在文档中心的页面如实提示刷新失败，并且不停下轮询。
  await outagePage.getByText(/刷新文档列表失败/).waitFor({ timeout: 15000 })
  const third = await startBackend({ python, cwd: root, port, env: fakeBackendEnv })
  children.push(third.child)
  logs.push(third.state)
  assert.ok(isRunning(third.state), `restarted verification backend exited right after startup. Logs: ${third.state.logs}`)
  const interrupted = await readJob(restart.job.id)
  assert.deepEqual([interrupted.status, interrupted.error_code, interrupted.run_id, interrupted.result], ['interrupted', 'service_restarted', null, null])
  assert.match(interrupted.error, /服务重启/)
  assert.equal((await getJson(`/api/documents/${restart.id}`)).requirements.length, 0)
  // 恢复之后：没有手动刷新，轮询自己续上，失败提示消失，行内徽标变成"已中断"。
  await outageRow.locator('[data-job-status="interrupted"]').waitFor({ timeout: 30000 })
  assert.equal(await outageRow.locator('[data-job-status]').innerText(), '已中断')
  await outagePage.getByText(/刷新文档列表失败/).waitFor({ state: 'hidden' })
  // 这个页面看着任务从进行中变成了已中断，所以它还应该给出那条提示。
  await outagePage.getByText('「浏览器验收-重启.txt」的分析任务已中断（服务重启时仍在进行），可以重试').waitFor()
  assert.ok(outageErrors.length > 0, 'the page left open did not poll while the backend was down')
  assert.ok(outageErrors.every(error => error.url.startsWith(`${base}/api/`) && error.text.includes('net::ERR_')), `console errors other than the induced connection failures: ${JSON.stringify(outageErrors)}`)
  await outagePage.screenshot({ path: path.join(output, 'documents-after-restart.png'), fullPage: true })
  await outagePage.close()
  console.log('PASS: a page left open through the restart reports the failed refresh, keeps polling and recovers to 已中断 without a reload (its only console errors are the induced connection failures)')
  await page2.goto(base)
  await openDocuments()
  const restartRow = rowOf(restartName)
  await restartRow.locator('[data-job-status="interrupted"]').waitFor()
  assert.equal(await restartRow.locator('[data-job-status]').innerText(), '已中断')
  detail = await openDetail(restartRow)
  assert.match(await detail.locator('.job-card .inline-error').innerText(), /服务重启时任务仍在进行中/)
  assert.equal(await detail.getByRole('button', { name: '重试' }).isEnabled(), true)
  assert.equal(await detail.getByRole('button', { name: '改用规则通道' }).isEnabled(), true)
  await page2.screenshot({ path: path.join(output, 'document-job-interrupted.png') })
  await closeDetail(detail)
  // 总览的"最近活动"用中文写出任务的审计事件，包括"改用规则通道"是用户在上一任务结束后的显式选择（最近活动只显示最新 6 条，所以在重试之前看）。
  const interruptedActivity = await readActivity('overview-job-audits.png')
  for (const expected of ['分析任务已创建', '分析任务失败', '分析任务已中断', '用户在任务', '结束后显式选择', '服务重启时被中断、未自动续跑']) {
    assert.ok(interruptedActivity.includes(expected), `the overview audit trail does not mention "${expected}": ${interruptedActivity}`)
  }
  console.log('PASS: fake LLM: restarting the backend while a job runs leaves it 已中断 (service_restarted) and it is not resumed')
  console.log('PASS: the overview audit trail names job events in Chinese and marks the switch to the rule channel as an explicit choice')

  // "重试"是同一模式的新任务，带 retry_of_job_id 指向被中断的任务：它仍然调用全部单元，不会改成规则候选。
  await openDocuments()
  detail = await openDetail(restartRow)
  const retried = page2.waitForResponse(response => response.url().endsWith('/api/analysis/jobs') && response.request().method() === 'POST')
  await detail.getByRole('button', { name: '重试' }).click()
  const retriedResponse = await retried
  assert.equal(retriedResponse.status(), 201, await retriedResponse.text())
  const retriedJob = await retriedResponse.json()
  assert.deepEqual([retriedJob.mode, retriedJob.status, retriedJob.retry_of_job_id], ['hybrid', 'queued', restart.job.id])
  await detail.locator(`.job-card[data-job-id="${retriedJob.id}"]`).getByRole('status', { name: '分析任务状态' }).filter({ hasText: '分析完成，待评审' }).waitFor({ timeout: 120000 })
  const redone = await waitJob(retriedJob.id, ['needs_review'])
  assert.deepEqual([redone.llm_calls, redone.units_done, redone.result.requirements_created], [redone.units_total, redone.units_total, 96])
  const retriedRequirements = (await getJson(`/api/documents/${restart.id}`)).requirements
  assert.deepEqual([retriedRequirements.length, retriedRequirements.every(item => item.source === 'llm')], [96, true])
  await closeDetail(detail)
  console.log('PASS: fake LLM: 重试 after an interruption creates a new hybrid job with retry_of_job_id and calls every unit again')

  // E. 上传区的模式选择决定入库后建的任务模式。"仅 LLM"没有规则安全网：假模型故意漏抽的"质保期"那句只是被统计，不会补成候选。
  const llmOnlyName = '浏览器验收-仅模型.txt'
  const llmOnly = await uploadThroughUi(page2, llmOnlyName, [
    '仅模型验收文档，以下各行都是独立的技术要求。',
    requirementLines(3, '仅模型验收'),
    '质保验收：供应商应提供不少于 36 个月的质保期，并在质保期内免费更换有缺陷的部件。',
  ].join('\n'), 'llm')
  assert.deepEqual([llmOnly.job.mode, llmOnly.job.status, llmOnly.job.units_total], ['llm', 'queued', 1])
  const llmOnlyJob = await waitJob(llmOnly.job.id, ['needs_review'])
  assert.deepEqual([llmOnlyJob.result.requirements_created, llmOnlyJob.result.needs_review, llmOnlyJob.model], [3, 0, 'fake-chat'])
  const llmOnlyRequirements = (await getJson(`/api/documents/${llmOnly.id}`)).requirements
  assert.deepEqual([llmOnlyRequirements.length, llmOnlyRequirements.every(item => item.source === 'llm')], [3, true])
  const llmOnlyRow = rowOf(llmOnlyName)
  await llmOnlyRow.locator('[data-job-status="needs_review"]').waitFor()
  detail = await openDetail(llmOnlyRow)
  const modeSelect = detail.getByLabel('抽取模式')
  // 详情里的模式选择决定按钮：选规则通道时只有"用规则通道抽取"，没有"开始 AI 分析"。
  await modeSelect.selectOption('rules')
  await detail.getByRole('button', { name: '用规则通道抽取' }).waitFor()
  assert.equal(await detail.getByRole('button', { name: '开始 AI 分析' }).count(), 0)
  await modeSelect.selectOption('hybrid')
  // 同一份内容换一种模式再分析是一次新的任务（201，不带 retry_of_job_id）：已有的 3 条不重复新增，只有安全网补进来的那句是新的，并且带着"需复核"。
  const again = page2.waitForResponse(response => response.url().endsWith('/api/analysis/jobs') && response.request().method() === 'POST')
  await detail.getByRole('button', { name: '开始 AI 分析' }).click()
  const againResponse = await again
  assert.equal(againResponse.status(), 201, await againResponse.text())
  const againJob = await againResponse.json()
  assert.deepEqual([againJob.mode, againJob.status, againJob.retry_of_job_id], ['hybrid', 'queued', null])
  const againCard = detail.locator(`.job-card[data-job-id="${againJob.id}"]`)
  await againCard.getByRole('status', { name: '分析任务状态' }).filter({ hasText: '分析完成，待评审' }).waitFor({ timeout: 60000 })
  assert.equal(await againCard.locator('.job-result').innerText(), '新增 1 条候选，其中 1 条需复核，另有 3 条与已有候选重复、未重复新增。判定明细见上方运行面板。')
  await page2.screenshot({ path: path.join(output, 'document-job-duplicates.png') })
  await closeDetail(detail)
  const againDone = await waitJob(againJob.id, ['needs_review'])
  assert.deepEqual([againDone.result.requirements_created, againDone.result.duplicates_existing, againDone.result.needs_review], [1, 3, 1])
  const againRequirements = (await getJson(`/api/documents/${llmOnly.id}`)).requirements
  assert.deepEqual([againRequirements.length, againRequirements.filter(item => item.needs_review).map(item => item.source)], [4, ['rules']])
  console.log('PASS: fake LLM: the upload mode select drives the job mode (llm-only adds no safety-net candidate); the dialog mode select drives its button; re-analysing in hybrid reports 1 new (需复核) and 3 duplicates without creating them again')

  // F. 工作线程忙的时候新任务排队：文档行显示"排队中"和这个任务一共要处理的单元数；排队中的任务在行内取消，立刻是"已取消"，一次模型都没有调用。
  const busyName = '浏览器验收-占用.txt'
  const busy = await uploadThroughUi(page2, busyName, ['占用验收文档，以下各行都是独立的技术要求。', requirementLines(96, '占用验收')].join('\n'), 'hybrid')
  await waitJob(busy.job.id, ['running'])
  const queuedName = '浏览器验收-排队.txt'
  const queuedDoc = await uploadThroughUi(page2, queuedName, '排队验收文档：变压器应满足排队验收第 1 组技术要求，并提供对应的出厂试验记录。', 'hybrid')
  const queuedBefore = await readJob(queuedDoc.job.id)
  assert.deepEqual([queuedBefore.status, queuedBefore.units_total, queuedBefore.units_done, queuedBefore.llm_calls, queuedBefore.started_at], ['queued', 1, 0, 0, null])
  const queuedRow = rowOf(queuedName)
  await queuedRow.locator('[data-job-status="queued"]').waitFor()
  assert.equal(await queuedRow.locator('[data-job-status]').innerText(), '排队中 · 0/1 单元')
  await page2.screenshot({ path: path.join(output, 'documents-job-queued.png'), fullPage: true })
  const queuedCancel = page2.waitForResponse(response => response.url().endsWith(`/api/analysis/jobs/${queuedDoc.job.id}/cancel`) && response.request().method() === 'POST')
  await queuedRow.getByRole('button', { name: `取消分析 ${queuedName}` }).click()
  const queuedCancelResponse = await queuedCancel
  assert.equal(queuedCancelResponse.status(), 200, await queuedCancelResponse.text())
  assert.equal((await queuedCancelResponse.json()).status, 'cancelled', 'cancelling a queued job must take effect immediately')
  await queuedRow.locator('[data-job-status="cancelled"]').waitFor({ timeout: 10000 })
  await page2.getByText(`「${queuedName}」的分析任务已取消`).waitFor()
  const queuedAfter = await readJob(queuedDoc.job.id)
  assert.deepEqual([queuedAfter.status, queuedAfter.cancel_requested, queuedAfter.started_at, queuedAfter.llm_calls, queuedAfter.run_id, queuedAfter.result], ['cancelled', true, null, 0, null, null])
  assert.deepEqual((await getJson(`/api/documents/${queuedDoc.id}`)).requirements, [])
  // 占着工作线程的那一份也在行内取消，不给后面的步骤留一个还在跑的任务；它是进行中取消，要等一次模型调用返回。
  const busyCancel = page2.waitForResponse(response => response.url().endsWith(`/api/analysis/jobs/${busy.job.id}/cancel`) && response.request().method() === 'POST')
  await rowOf(busyName).getByRole('button', { name: `取消分析 ${busyName}` }).click()
  assert.equal((await busyCancel).status(), 200)
  await rowOf(busyName).locator('[data-job-status="cancelled"]').waitFor({ timeout: 60000 })
  // 排队中取消的审计写的是真实的计数（0 / 1 单元），和进行中取消的那一份不是同一句。
  const queuedActivity = await readActivity()
  assert.ok(queuedActivity.includes('用户取消 · 已处理 0 / 1 单元'), `the overview audit trail does not show the real counts of the cancelled queued job: ${queuedActivity}`)
  console.log('PASS: fake LLM: a job queued behind a running one shows 排队中 with its planned unit count; cancelling it from the row takes effect immediately (已取消, 0 model calls, no candidates)')

  // G. 同一份文档上两个任务一起在（默认只有一个工作线程时就会这样）：较早的模型任务还在跑，之后在详情里再建一个任务，它排队等同一个线程。
  // 列表每行只带一个任务（这里是排队中的那一个）：还在调用模型的那个要靠界面自己记着，才看得见、取消得了，结束时才有提示和刷新。
  const stackedText = (topic, count) => ['同文档交叠验收文档，以下各行都是独立的技术要求。', requirementLines(count, topic)].join('\n')
  // 行里被挡住的那个模型任务的徽标带着说明（哪一种模式的任务），行里那一个任务自己的徽标没有：用它认出被挡住的那一个。
  const hiddenModelBadge = row => row.locator('[data-job-status][title="LLM + 规则安全网的分析任务"]')
  const createJobResponse = page => page.waitForResponse(response => response.url().endsWith('/api/analysis/jobs') && response.request().method() === 'POST')

  // G1. 较早的那个自己跑完：它不在行里那一个任务的位置上，结束时的提示和刷新仍然要发生。
  const stackedName = '浏览器验收-同文档交叠.txt'
  const stacked = await uploadThroughUi(page2, stackedName, stackedText('同文档交叠验收', 80), 'hybrid')
  await waitJob(stacked.job.id, ['running'])
  const stackedRow = rowOf(stackedName)
  detail = await openDetail(stackedRow)
  const stackedModelCard = detail.locator(`.job-card[data-job-id="${stacked.job.id}"]`)
  await stackedModelCard.getByRole('status', { name: '分析任务状态' }).filter({ hasText: /^(进行中|校验并写入) · 已处理 [1-9]\d* \/ \d+ 单元$/ }).waitFor({ timeout: 60000 })
  const laterCreated = createJobResponse(page2)
  await detail.getByLabel('抽取模式').selectOption('llm')
  await detail.getByRole('button', { name: '开始 AI 分析' }).click()
  const laterResponse = await laterCreated
  assert.equal(laterResponse.status(), 201, await laterResponse.text())
  const later = await laterResponse.json()
  assert.deepEqual([later.mode, later.status, later.document_id], ['llm', 'queued', stacked.id])
  const laterCard = detail.locator(`.job-card[data-job-id="${later.id}"]`)
  await laterCard.getByRole('status', { name: '分析任务状态' }).filter({ hasText: /^排队中 · 已处理 0 \/ \d+ 单元$/ }).waitFor()
  // 详情里两个任务各有自己的卡片：新建的排队中，早的那个还在进行；等新建请求收尾，它的"取消分析"恢复可用。
  assert.equal(await detail.locator('.job-card').count(), 2)
  assert.match(await stackedModelCard.getByRole('status', { name: '分析任务状态' }).innerText(), /^(进行中|校验并写入) · 已处理 [1-9]\d* \/ \d+ 单元$/)
  await stackedModelCard.getByRole('button', { name: '取消分析', enabled: true }).waitFor({ timeout: 15000 })
  // 列表行：行里那一个任务（排队中）之外，早的那个进行中的任务也有徽标；两个都能取消时按钮带上模式，让人分清取消的是哪一个。
  await stackedRow.locator('[data-job-status="queued"]').waitFor()
  await hiddenModelBadge(stackedRow).waitFor()
  assert.equal(await stackedRow.locator('[data-job-status]').count(), 2)
  assert.equal(await stackedRow.locator('.row-actions').getByRole('button', { name: `取消分析 ${stackedName}（仅 LLM）`, exact: true }).count(), 1)
  assert.equal(await stackedRow.locator('.row-actions').getByRole('button', { name: `取消分析 ${stackedName}（LLM + 规则安全网）`, exact: true }).count(), 1)
  await page2.screenshot({ path: path.join(output, 'document-job-stacked.png') })
  // 页面重新打开（新的页面会话，什么都没记得）时情形相同：列表每行只带一个任务，前端在某一行的当前任务换人时读一次文档详情，把其余还在进行的找回来。
  const stackedReopen = await browser.newPage({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 1 })
  const stackedReopenStage = watchPage(stackedReopen)
  await stackedReopen.goto(base)
  await stackedReopen.getByRole('button', { name: '导入招标文件' }).click()
  await stackedReopen.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  const stackedReopenRow = stackedReopen.locator('.document-row').filter({ hasText: stackedName })
  await stackedReopenRow.locator('[data-job-status="queued"]').waitFor()
  await hiddenModelBadge(stackedReopenRow).waitFor({ timeout: 30000 })
  assert.equal(await stackedReopenRow.locator('[data-job-status]').count(), 2)
  assert.equal(await stackedReopenRow.locator('.row-actions').getByRole('button', { name: `取消分析 ${stackedName}（LLM + 规则安全网）`, exact: true }).count(), 1)
  // 手机宽度下两个徽标叠在名称下面，不把页面撑宽。
  await stackedReopen.setViewportSize({ width: 375, height: 812 })
  await stackedReopen.screenshot({ path: path.join(output, 'documents-job-stacked-mobile.png'), fullPage: true })
  await assertNoPageOverflow(stackedReopen, 'Mobile documents with two jobs in progress')
  assertClean(stackedReopenStage, 'Stage 2 (reopened page)')
  await stackedReopen.close()
  await closeDetail(detail)
  // 较早的那个任务自己跑完：它的徽标消失，提示照常出现，行内的候选数刷新成它新增的条数——这时排队中的那个才刚开始跑。
  const stackedDone = await waitJob(stacked.job.id, ['needs_review'])
  await hiddenModelBadge(stackedRow).waitFor({ state: 'detached' })
  await page2.getByText(`「${stackedName}」分析完成，候选已进入待评审`).waitFor({ timeout: 15000 })
  assert.deepEqual([stackedDone.status, stackedDone.result.requirements_created], ['needs_review', 80])
  await stackedRow.locator('.document-stat').nth(1).getByText('80', { exact: true }).waitFor({ timeout: 15000 })
  assert.equal(await stackedRow.locator('[data-job-status]').count(), 1)
  // 排队中的那个接着跑完：内容相同、模式不同，80 条都和已有候选重复，不再新增。
  const laterDone = await waitJob(later.id, ['needs_review'])
  await stackedRow.locator('[data-job-status="needs_review"]').waitFor()
  assert.equal(await stackedRow.locator('[data-job-status]').count(), 1)
  assert.deepEqual([laterDone.status, laterDone.result.requirements_created, laterDone.result.duplicates_existing], ['needs_review', 0, 80])
  detail = await openDetail(stackedRow)
  assert.equal(await detail.locator('.job-card').count(), 1)
  assert.equal(await detail.locator('.job-card').getAttribute('data-job-id'), later.id)
  await closeDetail(detail)
  console.log('PASS: fake LLM: two jobs in progress on one document are both visible (dialog cards, row badges, cancel buttons with the mode), also on a freshly opened page and on a phone; the older one finishing on its own still gives its notice and refreshes the row')

  // G2. 在列表行里取消被挡住的那个：这个任务由列表自己轮询，取消之后照样先"正在取消"、再消失并提示；排队中的那个接着跑。
  // 后建的那一个选"仅 LLM"而不是规则通道：规则任务几毫秒就跑完，它结束的提示会立刻盖掉"已取消"那一条。
  const shadowedName = '浏览器验收-行内交叠取消.txt'
  const shadowed = await uploadThroughUi(page2, shadowedName, stackedText('行内交叠取消验收', 64), 'hybrid')
  await waitJob(shadowed.job.id, ['running'])
  const shadowedRow = rowOf(shadowedName)
  detail = await openDetail(shadowedRow)
  const shadowedCard = detail.locator(`.job-card[data-job-id="${shadowed.job.id}"]`)
  await shadowedCard.getByRole('status', { name: '分析任务状态' }).filter({ hasText: /^(进行中|校验并写入) · 已处理 [1-9]\d* \/ \d+ 单元$/ }).waitFor({ timeout: 60000 })
  const queuedCreated = createJobResponse(page2)
  await detail.getByLabel('抽取模式').selectOption('llm')
  await detail.getByRole('button', { name: '开始 AI 分析' }).click()
  const queuedResponse = await queuedCreated
  assert.equal(queuedResponse.status(), 201, await queuedResponse.text())
  const queuedBehind = await queuedResponse.json()
  assert.deepEqual([queuedBehind.mode, queuedBehind.status, queuedBehind.document_id], ['llm', 'queued', shadowed.id])
  await detail.locator(`.job-card[data-job-id="${queuedBehind.id}"]`).waitFor()
  assert.equal(await detail.locator('.job-card').count(), 2)
  await closeDetail(detail)
  await shadowedRow.locator('[data-job-status="queued"]').waitFor()
  await hiddenModelBadge(shadowedRow).waitFor()
  const shadowedCancel = page2.waitForResponse(response => response.url().endsWith(`/api/analysis/jobs/${shadowed.job.id}/cancel`) && response.request().method() === 'POST')
  await shadowedRow.locator('.row-actions').getByRole('button', { name: `取消分析 ${shadowedName}（LLM + 规则安全网）`, exact: true }).click()
  assert.equal((await shadowedCancel).status(), 200)
  await hiddenModelBadge(shadowedRow).filter({ hasText: /^正在取消/ }).waitFor({ timeout: 10000 })
  await hiddenModelBadge(shadowedRow).waitFor({ state: 'detached', timeout: 60000 })
  await page2.getByText(`「${shadowedName}」的分析任务已取消`).waitFor()
  const shadowedCancelled = await readJob(shadowed.job.id)
  assert.deepEqual([shadowedCancelled.status, shadowedCancelled.cancel_requested, shadowedCancelled.run_id], ['cancelled', true, null])
  const queuedBehindDone = await waitJob(queuedBehind.id, ['needs_review'])
  assert.deepEqual([queuedBehindDone.status, queuedBehindDone.result.requirements_created], ['needs_review', 64])
  await shadowedRow.locator('[data-job-status="needs_review"]').waitFor()
  assert.equal(await shadowedRow.locator('[data-job-status]').count(), 1)
  console.log('PASS: fake LLM: the job hidden behind a queued one is cancelled from the row by its mode-labelled button (正在取消 → gone, with its notice), and the queued one then finishes')

  // I. 证据模型与符合性建议（假模型）。这一节放在这里是因为它要求库里还没有已批准的需求、也没有证据条目：
  // 本地哈希向量下几乎任意两条文本的余弦都大于 0，只要有了已批准的需求或证据，检索就会有候选，"没有可用证据"就构造不出来。
  // 第二段的开抽屉助手：先点需求评审、按原文前 16 个字筛选、点这一行的"评审需求"按钮。
  const openRequirement2 = async target => {
    await page2.getByRole('button', { name: '需求评审', exact: true }).click()
    await page2.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
    await page2.getByLabel('筛选需求').fill(target.original_text.slice(0, 16))
    await page2.getByRole('button', { name: `评审需求 ${shortIdOf(target.id)}`, exact: true }).click()
    const opened = page2.getByRole('dialog', { name: `需求 ${requirementLabel(target.id)} 评审详情`, exact: true })
    await opened.waitFor()
    return opened
  }
  const closeRequirement2 = async opened => {
    await opened.getByRole('button', { name: '关闭需求详情' }).click()
    await opened.waitFor({ state: 'hidden' })
  }
  const requirementDialog2 = target => page2.getByRole('dialog', { name: `需求 ${requirementLabel(target.id)} 评审详情`, exact: true })
  const suggestionPanelOf = opened => opened.getByRole('region', { name: '符合性建议', exact: true })
  // 直接改接口的检查走脚本自己的 fetch，不经过页面：证据录入、撤销，以及故意得到的 409 / 422 不会被算成页面的错误响应。
  const postJson = (route, body) => fetch(`${base}${route}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) })
  const createEvidence = async body => {
    const response = await postJson('/api/evidence', body)
    const text = await response.text()
    assert.equal(response.status, 201, `creating evidence failed: ${text}`)
    return JSON.parse(text)
  }
  // 点"生成符合性建议"并等创建任务的响应：新建是 201；同一条需求、同一个重排选项已有进行中的任务时后端不新建，返回 200 和那个任务。
  const generateSuggestions = async (panel, rerank) => {
    const rerankBox = panel.getByLabel('启用 LLM 重排', { exact: true })
    if (rerank) await rerankBox.check()
    else assert.equal(await rerankBox.isChecked(), false, 'LLM 重排 must stay unchecked unless a step checks it')
    const sent = page2.waitForResponse(response => response.url().includes('/compliance-suggestions') && response.request().method() === 'POST')
    await panel.getByRole('button', { name: '生成符合性建议', exact: true }).click()
    const response = await sent
    const text = await response.text()
    assert.ok([200, 201].includes(response.status()), `generating a compliance suggestion failed: ${response.status()} ${text}`)
    return { job: JSON.parse(text), status: response.status() }
  }
  // 等任务到终态：这一节里的每一步都要求它走完（needs_review），失败时把任务对象带出来。
  const finishSuggestionJob = async job => {
    const finished = await waitJob(job.id, ['needs_review', 'failed', 'cancelled', 'interrupted'])
    assert.equal(finished.status, 'needs_review', `the compliance job ${job.id} did not finish: ${JSON.stringify(finished)}`)
    return finished
  }
  // 三条待评审的 LLM 候选，各用一条：第一条看"没有可用证据"，第二条走接受、保存、重排、驳回、失效，第三条看门 C 拒收。
  const multiModelCandidates = multiRequirements.filter(item => item.source === 'llm')
  const [noEvidenceTarget, complianceTarget, forgedTarget] = multiModelCandidates
  assert.ok(noEvidenceTarget && complianceTarget && forgedTarget, `this section needs three pending model-extracted candidates from ${multiName}`)
  assert.equal((await getJson('/api/requirements')).items.filter(item => item.workflow_state === 'approved').length, 0, 'no requirement may be approved before the "no usable evidence" step')
  assert.deepEqual((await getJson('/api/evidence')).items, [], 'no evidence may exist before the "no usable evidence" step')

  // I1. 没有任何已批准的需求和证据：不调用模型，直接生成"证据不足"的建议（待判断），卡片上只有"确认证据不足"。
  let suggestionDrawer = await openRequirement2(noEvidenceTarget)
  let suggestionPanel = suggestionPanelOf(suggestionDrawer)
  await suggestionPanel.getByText('还没有生成过符合性建议。', { exact: true }).waitFor()
  const noEvidenceGenerated = await generateSuggestions(suggestionPanel, false)
  assert.equal(noEvidenceGenerated.status, 201, 'the first compliance job of a requirement must be created (201)')
  assert.deepEqual([noEvidenceGenerated.job.job_type, noEvidenceGenerated.job.document_id, noEvidenceGenerated.job.requirement_id, noEvidenceGenerated.job.status], ['compliance', null, noEvidenceTarget.id, 'queued'])
  const noEvidenceJob = await finishSuggestionJob(noEvidenceGenerated.job)
  assert.equal(noEvidenceJob.llm_calls, 0, 'a suggestion without any evidence must not call the model')
  const noEvidenceDetail = await getJson(`/api/requirements/${noEvidenceTarget.id}`)
  assert.deepEqual([noEvidenceDetail.compliance_suggestions.length, noEvidenceDetail.compliance_suggestions[0].validation_status, noEvidenceDetail.compliance_suggestions[0].status, noEvidenceDetail.requirement.compliance_status, noEvidenceDetail.compliance_job.id], [1, 'unknown_no_evidence', 'unknown', 'unknown', noEvidenceJob.id])
  // 面板每 1.5 秒读一次任务，到终态后重新读详情：等卡片出现。
  const noEvidenceCard = suggestionPanel.locator('.compliance-card').first()
  await noEvidenceCard.locator('.status-unknown').waitFor({ timeout: 15000 })
  assert.equal(await noEvidenceCard.locator('.status-badge').innerText(), '待判断')
  assert.ok((await noEvidenceCard.innerText()).includes('未检索到可用的证据'), `the card of a suggestion without evidence must say so: ${await noEvidenceCard.innerText()}`)
  assert.equal(await noEvidenceCard.getByRole('button', { name: '确认证据不足', exact: true }).count(), 1)
  assert.equal(await noEvidenceCard.getByRole('button', { name: '接受建议', exact: true }).count(), 0)
  assert.equal(await suggestionPanel.getByRole('status', { name: '建议任务状态', exact: true }).count(), 0, 'the job line must go away once the job produced a suggestion')
  // 没有检索到任何证据时证据这一块照样渲染（复审第 7 条）：条数如实写 0，并写明向量路为什么是空的（这时库里还没有已批准的需求，也没有证据条目，一条向量都没有）。
  const noEvidenceList = noEvidenceCard.locator('.compliance-evidence')
  assert.equal(await noEvidenceList.count(), 1, 'a suggestion without any retrieved evidence must still render its evidence block')
  const noEvidenceListText = await noEvidenceList.innerText()
  for (const expected of ['检索到的证据（0 条，0 条可用）', '这次检索没有召回任何证据。']) assert.ok(noEvidenceListText.includes(expected), `the evidence block of a suggestion without evidence must say "${expected}": ${noEvidenceListText}`)
  assert.match(noEvidenceListText, /向量路为空：[^\n]*这次只做了关键词检索。/, `the evidence block must say why the vector path was empty: ${noEvidenceListText}`)
  assert.equal(await noEvidenceCard.locator('.evidence-candidate').count(), 0)

  // I1b. "确认证据不足"：接受接口不带任何覆盖字段（带了别的状态后端是 409）。建议记为已接受，符合性保持待判断，修订版本 +1，"确认并批准"仍然不可点。
  const noEvidenceSuggestion = noEvidenceDetail.compliance_suggestions[0]
  const confirmSent = page2.waitForResponse(response => response.url().includes(`/suggestions/${noEvidenceSuggestion.id}/accept`) && response.request().method() === 'POST')
  await noEvidenceCard.getByRole('button', { name: '确认证据不足', exact: true }).click()
  const confirmResponse = await confirmSent
  const confirmText = await confirmResponse.text()
  assert.equal(confirmResponse.status(), 200, confirmText)
  assert.deepEqual(confirmResponse.request().postDataJSON(), {}, 'confirming "no evidence" must not override anything')
  await page2.locator('.toast').getByText(`${requirementLabel(noEvidenceTarget.id)} 已接受符合性建议：待判断（修订版本 ${noEvidenceDetail.requirement.revision + 1}）`, { exact: true }).waitFor()
  let noEvidenceDialog = requirementDialog2(noEvidenceTarget)
  await noEvidenceDialog.locator('.compliance-card').first().locator('.compliance-decision').filter({ hasText: '已接受' }).waitFor({ timeout: 15000 })
  const afterConfirm = await getJson(`/api/requirements/${noEvidenceTarget.id}`)
  assert.deepEqual([afterConfirm.requirement.compliance_status, afterConfirm.requirement.revision, afterConfirm.requirement.workflow_state, afterConfirm.compliance_suggestions[0].decision, afterConfirm.compliance_suggestions[0].status, afterConfirm.audits[0].action], ['unknown', noEvidenceDetail.requirement.revision + 1, 'pending', 'accepted', 'unknown', 'compliance_suggestion_accepted'], 'confirming "no evidence" accepts the suggestion and leaves the compliance unknown')
  assert.equal(await noEvidenceDialog.getByRole('button', { name: '确认并批准' }).isDisabled(), true, 'a requirement whose compliance stays unknown must not be approved')
  // 人工在评审表单里把符合性改成"符合"并保存：正式符合性从此是人工填的值，这条已接受的建议被取代（带着相同的值保存则不动，见 I5）。
  await noEvidenceDialog.getByLabel('符合性判断').selectOption('met')
  await noEvidenceDialog.getByRole('button', { name: '保存评审' }).click()
  await page2.locator('.toast').getByText(`${requirementLabel(noEvidenceTarget.id)} 已保存，修订版本 ${noEvidenceDetail.requirement.revision + 2}`, { exact: true }).waitFor()
  noEvidenceDialog = requirementDialog2(noEvidenceTarget)
  const supersededCard = noEvidenceDialog.locator('.compliance-card').first()
  await supersededCard.locator('.compliance-decision').filter({ hasText: '已取代' }).waitFor({ timeout: 15000 })
  assert.equal((await supersededCard.getByRole('button', { name: '接受建议', exact: true }).count()) + (await supersededCard.getByRole('button', { name: '驳回建议', exact: true }).count()), 0, 'a superseded suggestion offers no action')
  const afterManual = await getJson(`/api/requirements/${noEvidenceTarget.id}`)
  assert.deepEqual([afterManual.requirement.compliance_status, afterManual.requirement.revision, afterManual.compliance_suggestions[0].decision, afterManual.audits[0].action, JSON.parse(afterManual.audits[0].detail).superseded_suggestions], ['met', noEvidenceDetail.requirement.revision + 2, 'superseded', 'requirement_updated', [noEvidenceSuggestion.id]], 'a manual compliance change must supersede the accepted suggestion and name it in the audit')
  await closeRequirement2(noEvidenceDialog)

  // I2. 录入三条证据（脚本自己的 fetch），正文都含目标需求的那句话：产品资料带适用范围和生效日期（可用），价格缺范围和日期，性能已过期。
  const targetSentence = complianceTarget.original_text
  const productData = await createEvidence({ kind: 'product_data', title: 'S13-240 产品数据表', content: `${targetSentence}该型号产品的技术数据与出厂试验记录见本表。`, source_ref: 'S13-240 产品数据表 · 第 3 页', scope: { 型号: 'S13-240' }, valid_from: '2026-01-01' })
  const priceNoScope = await createEvidence({ kind: 'price', title: 'S13-240 报价', content: `${targetSentence}该型号的报价见报价单。`, source_ref: '报价单 2026 · 第 1 页' })
  const performanceExpired = await createEvidence({ kind: 'performance', title: '温升试验报告', content: `${targetSentence}温升试验结果见报告。`, source_ref: '试验报告 · 第 5 页', scope: { 型号: 'S13-240' }, valid_from: '2018-01-01', valid_until: '2020-12-31' })
  assert.ok(!productData.revoked_at && !priceNoScope.revoked_at && !performanceExpired.revoked_at)
  suggestionDrawer = await openRequirement2(complianceTarget)
  suggestionPanel = suggestionPanelOf(suggestionDrawer)
  const partialGenerated = await generateSuggestions(suggestionPanel, false)
  assert.equal(partialGenerated.status, 201)
  const partialJob = await finishSuggestionJob(partialGenerated.job)
  assert.equal(partialJob.llm_calls, 1, 'a suggestion built on usable evidence makes exactly one model call without rerank')
  const partialDetail = await getJson(`/api/requirements/${complianceTarget.id}`)
  const revisionBefore = partialDetail.requirement.revision
  const partialSuggestion = partialDetail.compliance_suggestions[0]
  assert.deepEqual([partialSuggestion.status, partialSuggestion.validation_status, partialSuggestion.rerank_status, partialSuggestion.decision, partialSuggestion.evidence_links.map(link => link.ref)], ['partial', 'accepted', 'skipped', 'pending', [`evidence:${productData.id}`]])
  assert.equal(partialSuggestion.retrieval_snapshot.candidates.length, 3, 'the snapshot must hold every retrieved candidate, cited or not')
  assert.equal(partialSuggestion.retrieval_snapshot.candidates.filter(candidate => candidate.applicable).length, 1)
  // 卡片：部分符合；证据列表写出 3 条与可用的条数；三条都有类型、来源、适用范围、生效与失效日期和三路名次；没被引用的不适用证据写明原因。
  const partialCard = suggestionPanel.locator('.compliance-card').first()
  await partialCard.locator('.status-partial').waitFor({ timeout: 15000 })
  const partialCardText = await partialCard.innerText()
  assert.ok(partialCardText.includes('检索到的证据（3 条，1 条可用）'), `the evidence list must count every candidate and the usable ones: ${partialCardText}`)
  const evidenceRowOf = kind => partialCard.locator('.evidence-candidate').filter({ has: page2.locator('.evidence-kind', { hasText: new RegExp(`^${kind}$`) }) })
  const citedRowText = await evidenceRowOf('产品资料').innerText()
  const priceRowText = await evidenceRowOf('价格').innerText()
  const performanceRowText = await evidenceRowOf('性能').innerText()
  assert.equal(await partialCard.locator('.evidence-candidate').count(), 3)
  assert.equal(await partialCard.locator('.evidence-candidate[data-cited="true"]').count(), 1, 'exactly one candidate is cited')
  for (const [what, rowText] of [['产品资料', citedRowText], ['价格', priceRowText], ['性能', performanceRowText]]) {
    for (const field of ['来源', '适用范围', '生效日期', '失效日期']) assert.ok(rowText.includes(field), `the ${what} row does not show ${field}: ${rowText}`)
    for (const rank of [/关键词 #\d+/, /向量 #\d+/, /融合 #\d+/]) assert.match(rowText, rank, `the ${what} row does not show the rank ${rank}: ${rowText}`)
  }
  assert.match(citedRowText, /已引用/)
  assert.match(citedRowText, /可用/)
  assert.ok(citedRowText.includes('S13-240 产品数据表 · 第 3 页') && citedRowText.includes('型号：S13-240') && citedRowText.includes('2026-01-01') && citedRowText.includes('—'), `the cited row must show source, scope, dates and — for no expiry: ${citedRowText}`)
  assert.match(priceRowText, /不适用：缺少适用范围或日期，不能作为依据/, `a price without scope and dates cannot be used as evidence: ${priceRowText}`)
  assert.match(performanceRowText, /已失效/, `an expired performance report must be shown as expired: ${performanceRowText}`)
  assert.ok(!priceRowText.includes('已引用') && !performanceRowText.includes('已引用'), 'inapplicable candidates must not be marked as cited')
  assert.match(partialCardText, /本地哈希向量只用于链路联调，不代表语义召回质量。/, 'the panel must not claim semantic recall quality from local hash vectors')

  // I3. 接受建议：展开表单（备注、状态默认是建议的状态、偏差、澄清问题、假设），填备注、改掉模型给的偏差后确认。
  // 请求体只带备注和改过的偏差（没改的状态、澄清问题、假设不带，后端保留模型的原值）；审计同时记下模型值与人工值。
  // 需求的符合性与修订版本随之改变，最近一条审计是接受。
  await partialCard.getByRole('button', { name: '接受建议', exact: true }).click()
  const acceptForm = partialCard.locator('.compliance-form')
  await acceptForm.waitFor()
  assert.deepEqual(
    await acceptForm.locator('label').evaluateAll(labels => labels.map(label => [...label.childNodes].filter(node => node.nodeType === 3).map(node => node.textContent.trim()).join(''))),
    ['接受备注', '建议状态', '偏差', '澄清问题', '假设'],
    'the accept form must expose its five controls in this order',
  )
  assert.equal(await acceptForm.getByLabel('建议状态').inputValue(), 'partial', 'the status must default to the suggested status')
  assert.equal(await acceptForm.getByLabel('建议状态').locator('option:checked').innerText(), '部分符合')
  // 其余三项从建议上的值起填：偏差、澄清问题与假设（一行一条）。
  // 按标签开头的文字找，不用 getByLabel 的子串匹配：包裹"建议状态"下拉的 label 的文字里含有选项"存在偏差"，按子串找"偏差"会同时命中它。
  const acceptField = name => acceptForm.locator('label').filter({ hasText: new RegExp(`^${name}`) }).locator('textarea')
  assert.equal(
    await acceptField('偏差').inputValue(),
    partialSuggestion.deviation,
    'the deviation must start as the model wrote it',
  )
  assert.equal(await acceptField('澄清问题').inputValue(), partialSuggestion.clarifications.join('\n'), 'the clarifications must start as the model wrote them, one per line')
  assert.equal(await acceptField('假设').inputValue(), partialSuggestion.assumptions.join('\n'), 'the assumptions must start as the model wrote them, one per line')
  const acceptNote = '已核对产品数据表，适用范围与型号一致。'
  const overriddenDeviation = '人工核对：产品数据表覆盖第 002 项，缺少出厂试验记录。'
  await acceptForm.getByLabel('接受备注').fill(acceptNote)
  await acceptField('偏差').fill(overriddenDeviation)
  const acceptSent = page2.waitForResponse(response => response.url().includes(`/suggestions/${partialSuggestion.id}/accept`) && response.request().method() === 'POST')
  await acceptForm.getByRole('button', { name: '确认接受建议', exact: true }).click()
  const acceptResponse = await acceptSent
  const acceptText = await acceptResponse.text()
  assert.equal(acceptResponse.status(), 200, acceptText)
  assert.deepEqual(acceptResponse.request().postDataJSON(), { note: acceptNote, deviation: overriddenDeviation }, 'the accept request must carry the note and only the fields the person changed')
  await page2.locator('.toast').getByText(`${requirementLabel(complianceTarget.id)} 已接受符合性建议：部分符合（修订版本 ${revisionBefore + 1}）`, { exact: true }).waitFor()
  // 接受改了修订版本：抽屉按 key 重新挂载，面板重建并重新读详情。等卡片显示"已接受"。
  let complianceRequirementDialog = requirementDialog2(complianceTarget)
  const acceptedCard = complianceRequirementDialog.locator('.compliance-card').first()
  await acceptedCard.locator('.compliance-decision').filter({ hasText: '已接受' }).waitFor({ timeout: 15000 })
  assert.equal(await complianceRequirementDialog.locator('.drawer-badges .status-partial').innerText(), '部分符合', 'the compliance badge of the drawer must follow the accepted suggestion')
  assert.equal(await complianceRequirementDialog.getByLabel('符合性判断').inputValue(), 'partial', 'the review form must show the new compliance at once')
  assert.equal(await complianceRequirementDialog.locator('.compliance-card').first().getByRole('button', { name: '接受建议', exact: true }).count(), 0, 'an accepted suggestion cannot be accepted again')
  // 卡片上是生效的值：人工改过的偏差，没有改的澄清问题与假设照模型的原样。
  const acceptedCardText = await acceptedCard.innerText()
  assert.ok(acceptedCardText.includes(overriddenDeviation) && !acceptedCardText.includes(partialSuggestion.deviation), `the accepted card must show the deviation the person wrote: ${acceptedCardText}`)
  for (const item of [...partialSuggestion.clarifications, ...partialSuggestion.assumptions]) assert.ok(acceptedCardText.includes(item), `the accepted card must keep the model's unchanged item "${item}": ${acceptedCardText}`)
  const afterAccept = await getJson(`/api/requirements/${complianceTarget.id}`)
  assert.deepEqual([afterAccept.requirement.compliance_status, afterAccept.requirement.revision, afterAccept.requirement.workflow_state, afterAccept.audits[0].action, afterAccept.compliance_suggestions[0].decision, afterAccept.compliance_suggestions[0].decision_note, afterAccept.compliance_suggestions[0].deviation], ['partial', revisionBefore + 1, 'pending', 'compliance_suggestion_accepted', 'accepted', acceptNote, overriddenDeviation])
  // 审计的 overrides 只列人工带了的字段，写成 {字段: [模型值, 人工值]}。
  assert.deepEqual(JSON.parse(afterAccept.audits[0].detail).overrides, { deviation: [partialSuggestion.deviation, overriddenDeviation] }, 'the audit must record the model value and the human value of the one field that was changed')

  // I4. 接受之后抽屉重新挂载并回到顶部：建议面板要滚回可见——.compliance-panel 的上沿落在 .drawer-scroll 的可视范围里，而且靠上（不是停在几百像素之下）。
  const panelBox = await complianceRequirementDialog.locator('.compliance-panel').boundingBox()
  const scrollBox = await complianceRequirementDialog.locator('.drawer-scroll').boundingBox()
  assert.ok(panelBox && scrollBox, `could not measure the suggestion panel: ${JSON.stringify({ panelBox, scrollBox })}`)
  const panelOffset = panelBox.y - scrollBox.y
  assert.ok(panelOffset >= -1 && panelOffset + panelBox.height > 0, `the suggestion panel is outside the visible part of the drawer after accepting: ${JSON.stringify({ panelBox, scrollBox })}`)
  assert.ok(panelOffset < scrollBox.height / 2, `the suggestion panel was not scrolled back near the top after the drawer remounted: ${JSON.stringify({ panelBox, scrollBox })}`)

  // I5. 接着点"保存评审"：抽屉每次保存都原样带着符合性，值没有变，所以这条建议仍是已接受（不是已取代）；修订版本再加 1。
  await complianceRequirementDialog.getByRole('button', { name: '保存评审' }).click()
  await page2.locator('.toast').getByText(`${requirementLabel(complianceTarget.id)} 已保存，修订版本 ${revisionBefore + 2}`, { exact: true }).waitFor()
  complianceRequirementDialog = requirementDialog2(complianceTarget)
  await complianceRequirementDialog.locator('.compliance-card').first().locator('.compliance-decision').filter({ hasText: '已接受' }).waitFor({ timeout: 15000 })
  const afterSave = await getJson(`/api/requirements/${complianceTarget.id}`)
  assert.deepEqual([afterSave.requirement.compliance_status, afterSave.requirement.revision, afterSave.compliance_suggestions[0].decision], ['partial', revisionBefore + 2, 'accepted'], 'saving the review with the same compliance must not supersede the accepted suggestion')
  assert.equal(afterSave.compliance_suggestions.length, 1)

  // I6. 勾选"LLM 重排"再生成一条：两次模型调用（重排 + 建议）。假模型把候选倒序返回，被引用的那一条带重排名次和说明。
  suggestionPanel = suggestionPanelOf(complianceRequirementDialog)
  assert.equal(await suggestionPanel.getByLabel('启用 LLM 重排', { exact: true }).isChecked(), false, 'the rerank checkbox is opt-in and must be reset by the remount')
  const rerankGenerated = await generateSuggestions(suggestionPanel, true)
  assert.equal(rerankGenerated.status, 201)
  assert.deepEqual([rerankGenerated.job.job_type, rerankGenerated.job.units_total, rerankGenerated.job.prompt_version], ['compliance', 2, 'compliance-v1'], 'a compliance job with rerank plans two model calls')
  const complianceRerankJob = await finishSuggestionJob(rerankGenerated.job)
  assert.equal(complianceRerankJob.llm_calls, 2, 'rerank plus suggestion are two model calls')
  const rerankDetail = await getJson(`/api/requirements/${complianceTarget.id}`)
  const rerankSuggestion = rerankDetail.compliance_suggestions[0]
  assert.notEqual(rerankSuggestion.id, partialSuggestion.id)
  assert.deepEqual([rerankSuggestion.rerank_status, rerankSuggestion.decision, rerankSuggestion.evidence_links.map(link => link.ref)], ['applied', 'pending', [`evidence:${productData.id}`]])
  const citedLink = rerankSuggestion.evidence_links[0]
  assert.equal(typeof citedLink.rerank_rank, 'number')
  const rerankCard = complianceRequirementDialog.locator('.compliance-card').first()
  const citedRow = rerankCard.locator('.evidence-candidate[data-cited="true"]')
  await citedRow.locator('.rerank-pill').waitFor({ timeout: 15000 })
  assert.equal(await citedRow.count(), 1)
  assert.ok((await citedRow.innerText()).includes(`LLM 重排 #${citedLink.rerank_rank}`), `the cited evidence must show its rerank rank from the snapshot: ${await citedRow.innerText()}`)
  assert.match(await citedRow.locator('.rerank-reason').innerText(), /假模型/, 'the cited evidence must show the applicability note the model gave')
  // 驳回：原因为空时不可确认；填了原因之后卡片写明"已驳回 · 原因"。需求与修订版本不变，第一条建议仍是已接受。
  await rerankCard.getByRole('button', { name: '驳回建议', exact: true }).click()
  const suggestionRejectBox = rerankCard.locator('.compliance-reject-box')
  await suggestionRejectBox.waitFor()
  assert.equal(await suggestionRejectBox.getByRole('button', { name: '确认驳回建议', exact: true }).isDisabled(), true, '确认驳回建议 must be disabled while the reason is empty')
  const suggestionRejectReason = '证据的适用范围与本项目的型号不一致。'
  await suggestionRejectBox.getByLabel('驳回建议原因').fill(suggestionRejectReason)
  const rejectSent = page2.waitForResponse(response => response.url().includes(`/suggestions/${rerankSuggestion.id}/reject`) && response.request().method() === 'POST')
  await suggestionRejectBox.getByRole('button', { name: '确认驳回建议', exact: true }).click()
  const rejectResponse = await rejectSent
  assert.equal(rejectResponse.status(), 200, await rejectResponse.text())
  await rerankCard.locator('.compliance-decision').filter({ hasText: `已驳回 · 原因：${suggestionRejectReason}` }).waitFor({ timeout: 15000 })
  assert.equal(await rerankCard.getByRole('button', { name: '驳回建议', exact: true }).count(), 0)
  const afterReject = await getJson(`/api/requirements/${complianceTarget.id}`)
  assert.deepEqual([afterReject.requirement.revision, afterReject.compliance_suggestions[0].decision, afterReject.compliance_suggestions[0].decision_note, afterReject.compliance_suggestions[1].decision], [revisionBefore + 2, 'rejected', suggestionRejectReason, 'accepted'], 'rejecting a suggestion must leave the requirement and the earlier acceptance untouched')
  await closeRequirement2(complianceRequirementDialog)
  // 总览的"最近活动"用中文写出接受与驳回；接受那条写出人工改了哪一项（模型值 → 人工值）。
  const complianceActivity = await readActivity()
  for (const expected of ['符合性建议已接受', '符合性建议已驳回', `人工修改 1 项：偏差：${partialSuggestion.deviation} → ${overriddenDeviation}`]) assert.ok(complianceActivity.includes(expected), `the overview audit trail does not mention "${expected}": ${complianceActivity}`)

  // I6b. 批准一条需求（人工确认过符合性才能批准）：从这一刻起它成为别的需求的历史证据——生效日期就是批准时间，版本是它的修订版本，
  // 适用范围写它所在的文档。给另一条需求生成建议时，它出现在检索到的证据里，被引用时带正文。
  suggestionDrawer = await openRequirement2(noEvidenceTarget)
  assert.equal(await suggestionDrawer.getByLabel('符合性判断').inputValue(), 'met', 'the compliance set by hand in I1b must still be there')
  const approveSent = page2.waitForResponse(response => response.url().includes(`/api/requirements/${noEvidenceTarget.id}`) && response.request().method() === 'PATCH')
  await suggestionDrawer.getByRole('button', { name: '确认并批准' }).click()
  const approveResponse = await approveSent
  const approveText = await approveResponse.text()
  assert.equal(approveResponse.status(), 200, approveText)
  assert.equal(JSON.parse(approveText).requirement.workflow_state, 'approved')
  await suggestionDrawer.waitFor({ state: 'hidden' })
  const historicalDetail = await getJson(`/api/requirements/${noEvidenceTarget.id}`)
  assert.deepEqual([historicalDetail.requirement.workflow_state, historicalDetail.requirement.compliance_status], ['approved', 'met'])
  suggestionDrawer = await openRequirement2(complianceTarget)
  suggestionPanel = suggestionPanelOf(suggestionDrawer)
  const historicalGenerated = await generateSuggestions(suggestionPanel, false)
  await finishSuggestionJob(historicalGenerated.job)
  const historicalSuggestionDetail = await getJson(`/api/requirements/${complianceTarget.id}`)
  const historicalSuggestion = historicalSuggestionDetail.compliance_suggestions[0]
  const historicalRef = `requirement:${noEvidenceTarget.id}`
  const historicalCandidate = historicalSuggestion.retrieval_snapshot.candidates.find(candidate => candidate.ref === historicalRef)
  assert.ok(historicalCandidate, `an approved requirement must be retrieved as historical evidence: ${JSON.stringify(historicalSuggestion.retrieval_snapshot.candidates.map(candidate => candidate.ref))}`)
  assert.deepEqual(
    [historicalCandidate.kind, historicalCandidate.applicable, historicalCandidate.inapplicable_reason, historicalCandidate.title, historicalCandidate.source_ref, historicalCandidate.scope, historicalCandidate.version, historicalCandidate.cited, historicalCandidate.valid_until],
    ['historical_requirement', true, null, noEvidenceTarget.normalized_text, `${noEvidenceTarget.document_name} · ${noEvidenceTarget.source_locator}`, { 来源文档: noEvidenceTarget.document_name }, `修订 ${historicalDetail.requirement.revision}`, true, null],
    'a historical requirement must be carried into the snapshot with its source, scope, revision and applicability',
  )
  assert.ok(historicalCandidate.valid_from, 'the approval time must be the effective date of a historical requirement')
  const historicalLink = historicalSuggestion.evidence_links.find(link => link.ref === historicalRef)
  assert.ok(historicalLink && historicalLink.text.includes(noEvidenceTarget.original_text), `a cited historical requirement must carry its text: ${JSON.stringify(historicalLink)}`)
  assert.deepEqual([historicalSuggestion.validation_status, historicalSuggestion.decision, historicalSuggestion.evidence_links.length], ['accepted', 'pending', 2], 'the fake model cites the two applicable candidates: the product data and the historical requirement')
  // 界面：证据列表里这一条写明"历史需求"、标题、来源、适用范围、批准时间（本地时间，不是原样的时间戳）、修订版本，并且已引用。
  const historicalCard = suggestionDrawer.locator('.compliance-card').first()
  const historicalRow = historicalCard.locator('.evidence-candidate[data-cited="true"]').filter({ has: page2.locator('.evidence-kind', { hasText: /^历史需求$/ }) })
  await historicalRow.waitFor({ timeout: 15000 })
  const historicalRowText = await historicalRow.innerText()
  // 期望的批准时间在页面里按浏览器自己的时区算（与界面用的是同一种换算）。
  const approvalText = await page2.evaluate(value => { const stamp = new Date(value); const pad = part => String(part).padStart(2, '0'); return `${stamp.getFullYear()}-${pad(stamp.getMonth() + 1)}-${pad(stamp.getDate())} ${pad(stamp.getHours())}:${pad(stamp.getMinutes())}` }, historicalCandidate.valid_from)
  for (const expected of ['历史需求', noEvidenceTarget.normalized_text, historicalCandidate.source_ref, `来源文档：${noEvidenceTarget.document_name}`, approvalText, `修订 ${historicalDetail.requirement.revision}`, '已引用', '可用', '版本']) {
    assert.ok(historicalRowText.includes(expected), `the historical requirement row does not show "${expected}": ${historicalRowText}`)
  }
  assert.ok(!historicalRowText.includes(historicalCandidate.valid_from), `the approval time must be shown in local time, not as the raw timestamp: ${historicalRowText}`)
  assert.match(await historicalCard.innerText(), /检索到的证据（4 条，2 条可用）/, 'the evidence list must count the historical requirement among the candidates')
  await closeRequirement2(suggestionDrawer)

  // I6c. 需求的类别被改成日期敏感的类别（复审第 1、6 条）：建议不会因此失效，但它引用的证据此刻已不能作为依据，照模型给的结论接受会被后端拒绝（409）。
  // 界面要先拦住：卡片写明，证据列表标出那一条，接受表单只放行"确认为待判断"。过期失效走的是同一个字段，没法在验收里等它发生，所以用类别变更来构造。
  // 放在 I7 之前：那之后库里有一条正文带"（伪造证据）"的证据，只要它出现在候选里假模型就引用不存在的 ID、建议过不了门 C，构造不出一条可以被接受的待处理建议。
  // 文档和证据由脚本自己编：这句话没有一个双字词出现在库里已有的证据里，关键词路只召回下面新录入的这一条，假模型一定引用它。
  const recategorisedName = '浏览器验收-类别变更.txt'
  const recategorisedLine = '现场培训：卖方应在交接时为运维人员演示装箱明细的核对方法。'
  const recategorisedForm = new FormData()
  recategorisedForm.append('file', new Blob([recategorisedLine], { type: 'text/plain' }), recategorisedName)
  recategorisedForm.append('mode', 'hybrid')
  const recategorisedUpload = await fetch(`${base}/api/documents`, { method: 'POST', body: recategorisedForm })
  const recategorisedUploadText = await recategorisedUpload.text()
  assert.equal(recategorisedUpload.status, 201, `uploading ${recategorisedName} failed: ${recategorisedUploadText}`)
  const recategorisedDoc = JSON.parse(recategorisedUploadText)
  const recategorisedJob = await waitJob(recategorisedDoc.job.id, ['needs_review', 'failed'])
  assert.equal(recategorisedJob.status, 'needs_review', `the extraction of ${recategorisedName} did not finish: ${JSON.stringify(recategorisedJob)}`)
  const recategorisedRequirements = (await getJson('/api/requirements')).items.filter(item => item.document_id === recategorisedDoc.id)
  assert.deepEqual(recategorisedRequirements.map(item => item.original_text), [recategorisedLine], `${recategorisedName} must yield exactly one requirement carrying the sentence: ${JSON.stringify(recategorisedRequirements)}`)
  const recategorisedTarget = recategorisedRequirements[0]
  assert.ok(!['性能参数', '标准与认证', '交付与验收', '商务与合同'].includes(recategorisedTarget.category), `this step needs a requirement whose category is not date-sensitive: ${recategorisedTarget.category}`)
  const undatedEvidence = await createEvidence({ kind: 'product_data', title: '装箱明细说明', content: `${recategorisedLine}这份说明没有写适用范围，也没有生效日期。`, source_ref: '装箱明细说明 · 第 1 页' })
  // 文档是脚本直接传的：需求矩阵手里的列表还是旧的，重新加载页面才看得到这条新需求。
  await page2.reload()
  await page2.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  suggestionDrawer = await openRequirement2(recategorisedTarget)
  suggestionPanel = suggestionPanelOf(suggestionDrawer)
  const recategorisedGenerated = await generateSuggestions(suggestionPanel, false)
  await finishSuggestionJob(recategorisedGenerated.job)
  const undatedRef = `evidence:${undatedEvidence.id}`
  const beforeRecategorised = await getJson(`/api/requirements/${recategorisedTarget.id}`)
  const recategorisedSuggestion = beforeRecategorised.compliance_suggestions[0]
  assert.deepEqual([recategorisedSuggestion.validation_status, recategorisedSuggestion.decision, recategorisedSuggestion.unusable_evidence], ['accepted', 'pending', []], 'while the category is not date-sensitive the evidence without scope and date can be used')
  assert.ok(recategorisedSuggestion.evidence_links.some(link => link.ref === undatedRef), `the fake model must cite the evidence without scope and date: ${JSON.stringify(recategorisedSuggestion.evidence_links.map(link => link.ref))}`)
  // 界面：此刻证据都能用，卡片上没有警告，接受表单可以照原样提交。
  const undatedCard = suggestionDrawer.locator(`.compliance-card[data-suggestion-id="${recategorisedSuggestion.id}"]`)
  await undatedCard.locator('.status-partial').waitFor({ timeout: 15000 })
  assert.equal(await undatedCard.locator('.compliance-warning, .evidence-candidate[data-unusable="true"]').count(), 0, 'nothing is marked while the evidence can still be used')
  await undatedCard.getByRole('button', { name: '接受建议', exact: true }).click()
  assert.equal(await undatedCard.getByRole('button', { name: '确认接受建议', exact: true }).isDisabled(), false, 'the suggestion can be accepted as it is while its evidence can still be used')
  await undatedCard.getByRole('button', { name: '取消接受建议', exact: true }).click()
  await closeRequirement2(suggestionDrawer)
  // 把需求的类别改成日期敏感的"性能参数"（脚本直接改接口）：这类需求引用的每条证据都必须带适用范围和生效日期。
  const recategorise = await fetch(`${base}/api/requirements/${recategorisedTarget.id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ category: '性能参数' }) })
  const recategoriseText = await recategorise.text()
  assert.equal(recategorise.status, 200, `changing the category failed: ${recategoriseText}`)
  const categoryDateReason = '这类需求引用的证据必须带适用范围和日期，不能作为依据'
  const afterRecategorised = await getJson(`/api/requirements/${recategorisedTarget.id}`)
  assert.deepEqual([afterRecategorised.requirement.category, afterRecategorised.compliance_suggestions.length, afterRecategorised.compliance_suggestions[0].decision, afterRecategorised.compliance_suggestions[0].invalidated_at, afterRecategorised.compliance_suggestions[0].unusable_evidence], ['性能参数', 1, 'pending', null, [{ ref: undatedRef, reason: categoryDateReason }]], 'a category change must neither invalidate the suggestion nor go unnoticed: the read reports the evidence that can no longer be used')
  suggestionDrawer = await openRequirement2(recategorisedTarget)
  const changedCard = suggestionDrawer.locator(`.compliance-card[data-suggestion-id="${recategorisedSuggestion.id}"]`)
  await changedCard.locator('.compliance-warning').waitFor({ timeout: 15000 })
  assert.equal(await changedCard.locator('.compliance-warning').innerText(), '所引用的证据里有 1 条此刻已不能作为依据（证据列表里已标出）：照模型给的结论接受会被拒绝。可以把建议状态改成“待判断”后确认，或者重新生成建议。')
  assert.match(await changedCard.locator('.compliance-evidence-title').innerText(), /检索到的证据（\d+ 条，生成时 \d+ 条可用，其中 1 条现已不能作为依据）/, `the evidence list must say that its usable count was true at generation time: ${await changedCard.locator('.compliance-evidence-title').innerText()}`)
  const changedRow = changedCard.locator('.evidence-candidate[data-unusable="true"]')
  assert.equal(await changedRow.count(), 1, 'exactly the evidence without scope and date is marked')
  const changedRowText = await changedRow.innerText()
  for (const expected of ['装箱明细说明', '已引用', '现已不能作为依据', `生成时可用；现在：${categoryDateReason}`]) assert.ok(changedRowText.includes(expected), `the evidence row must say "${expected}": ${changedRowText}`)
  await changedRow.scrollIntoViewIfNeeded()
  await page2.screenshot({ path: path.join(output, 'compliance-evidence-unusable.png') })
  // 接受表单：照模型给的"部分符合"提交会被拒绝——确认按钮不可点并写明出路；把建议状态改成"待判断"才可以确认。这里不提交，关掉抽屉后用接口验证后端的规则。
  await changedCard.getByRole('button', { name: '接受建议', exact: true }).click()
  const changedForm = changedCard.locator('.compliance-form')
  await changedForm.waitFor()
  assert.equal(await changedForm.getByRole('button', { name: '确认接受建议', exact: true }).isDisabled(), true, 'accepting the model verdict as it is must be blocked while its evidence can no longer be used')
  assert.ok((await changedForm.innerText()).includes('所引用的证据里有 1 条此刻已不能作为依据：不能据此判定为“部分符合”。可以把建议状态改成“待判断”后确认，或者取消后重新生成建议。'), `the accept form must say why it is blocked and what to do: ${await changedForm.innerText()}`)
  await changedForm.getByLabel('建议状态').selectOption('unknown')
  assert.equal(await changedForm.getByRole('button', { name: '确认接受建议', exact: true }).isDisabled(), false, 'confirming the suggestion as 待判断 does not depend on evidence and must be allowed')
  await changedForm.getByLabel('建议状态').selectOption('partial')
  assert.equal(await changedForm.getByRole('button', { name: '确认接受建议', exact: true }).isDisabled(), true)
  await changedForm.getByRole('button', { name: '取消接受建议', exact: true }).click()
  await closeRequirement2(suggestionDrawer)
  // 接口层：照原样接受是 409，原因里带着是哪条证据、为什么；需求不变。确认为待判断不依赖证据，是 200。
  const refusedAccept = await postJson(`/api/requirements/${recategorisedTarget.id}/suggestions/${recategorisedSuggestion.id}/accept`, {})
  const refusedAcceptText = await refusedAccept.text()
  assert.equal(refusedAccept.status, 409, `accepting a suggestion whose evidence can no longer be used must be refused: ${refusedAcceptText}`)
  const refusedDetail = JSON.parse(refusedAcceptText).detail
  assert.ok(refusedDetail.startsWith('建议所依赖的证据此刻不能作为依据：') && refusedDetail.includes(`${undatedRef} ${categoryDateReason}`), `the refusal must name the evidence and the reason: ${refusedAcceptText}`)
  assert.equal((await getJson(`/api/requirements/${recategorisedTarget.id}`)).requirement.compliance_status, 'unknown', 'a refused acceptance must leave the requirement untouched')
  const allowedAccept = await postJson(`/api/requirements/${recategorisedTarget.id}/suggestions/${recategorisedSuggestion.id}/accept`, { status: 'unknown' })
  const allowedAcceptText = await allowedAccept.text()
  assert.equal(allowedAccept.status, 200, `confirming the suggestion as 待判断 must be allowed: ${allowedAcceptText}`)
  assert.deepEqual([(await getJson(`/api/requirements/${recategorisedTarget.id}`)).requirement.compliance_status, JSON.parse(allowedAcceptText).suggestion.decision], ['unknown', 'accepted'])
  // 这一段用的文档和证据只用来构造这一步：删掉文档、撤销证据，后面的步骤回到这一步之前的状态。
  const recategorisedDelete = await fetch(`${base}/api/documents/${recategorisedDoc.id}`, { method: 'DELETE' })
  assert.equal(recategorisedDelete.status, 200, `deleting ${recategorisedName} failed: ${await recategorisedDelete.text()}`)
  const undatedRevoke = await postJson(`/api/evidence/${undatedEvidence.id}/revoke`, { reason: '验收样例用完' })
  assert.equal(undatedRevoke.status, 200, `revoking the evidence of ${recategorisedName} failed: ${await undatedRevoke.text()}`)
  console.log('PASS: review fixes: after the category of a requirement becomes date-sensitive its pending suggestion is not invalidated but warns, marks the evidence that can no longer be used and blocks accepting anything but 待判断 (the API refuses the model verdict with 409 and allows 待判断)')

  // I7. 门 C：录入一条正文含"（伪造证据）"的证据，假模型会引用一个不存在的证据 ID。建议被拒收并落库：卡片写明原因，没有接受按钮；接口层接受它是 409。
  const forgedEvidence = await createEvidence({ kind: 'product_data', title: '门 C 验收样例', content: `${forgedTarget.original_text}这一条用来观察校验门 C（伪造证据）。`, source_ref: '验收样例 · 第 9 页', scope: { 型号: 'S13-240' }, valid_from: '2026-01-01' })
  assert.ok(forgedEvidence.id)
  suggestionDrawer = await openRequirement2(forgedTarget)
  suggestionPanel = suggestionPanelOf(suggestionDrawer)
  const forgedGenerated = await generateSuggestions(suggestionPanel, false)
  await finishSuggestionJob(forgedGenerated.job)
  const forgedDetail = await getJson(`/api/requirements/${forgedTarget.id}`)
  const forgedSuggestion = forgedDetail.compliance_suggestions[0]
  assert.deepEqual([forgedSuggestion.validation_status, forgedSuggestion.decision], ['rejected', 'pending'])
  assert.equal(forgedSuggestion.status, 'met', 'a rejected suggestion keeps the status the model gave')
  assert.ok(forgedSuggestion.validation_errors.some(error => /^evidence_ref_unknown[:：]/.test(error)), `gate C must report the unknown evidence id: ${JSON.stringify(forgedSuggestion.validation_errors)}`)
  assert.deepEqual([forgedDetail.requirement.compliance_status, forgedDetail.requirement.revision], ['unknown', forgedTarget.revision], 'a rejected suggestion must not touch the requirement')
  const forgedCard = suggestionPanel.locator('.compliance-card').first()
  await forgedCard.locator('.compliance-rejected').waitFor({ timeout: 15000 })
  const forgedCardText = await forgedCard.innerText()
  for (const expected of ['建议被校验门拒收', '引用了候选之外的证据 ID']) assert.ok(forgedCardText.includes(expected), `the rejected suggestion must say "${expected}": ${forgedCardText}`)
  assert.equal(await forgedCard.getByRole('button', { name: '接受建议', exact: true }).count(), 0, 'a suggestion rejected by gate C must not offer acceptance')
  const acceptRejected = await postJson(`/api/requirements/${forgedTarget.id}/suggestions/${forgedSuggestion.id}/accept`, {})
  assert.deepEqual([acceptRejected.status, (await acceptRejected.json()).detail], [409, '建议被校验门拒收，不能接受'], 'accepting a suggestion rejected by gate C must be refused')

  // I7c. 重排被拒收：候选的正文里带"（伪造重排）"时，假模型在重排结果里多返回一个不在候选里的证据 ID。重排校验整份拒收、保持融合顺序，建议照常生成：
  // 卡片的证据列表写明"LLM 重排已拒收"和后端给的原因，没有任何重排名次，顺序就是融合名次。
  const forgedRerankEvidence = await createEvidence({ kind: 'product_data', title: '伪造重排样例', content: `${forgedTarget.original_text}这一条用来观察重排结果被整份拒收（伪造重排）。`, source_ref: '验收样例 · 第 11 页', scope: { 型号: 'S13-240' }, valid_from: '2026-01-01' })
  const rerankRejectedGenerated = await generateSuggestions(suggestionPanel, true)
  assert.equal(rerankRejectedGenerated.status, 201)
  const rerankRejectedJob = await finishSuggestionJob(rerankRejectedGenerated.job)
  assert.equal(rerankRejectedJob.llm_calls, 2, 'a rejected rerank is still a call: rerank plus suggestion')
  const rerankRejectedDetail = await getJson(`/api/requirements/${forgedTarget.id}`)
  const rerankRejectedSuggestion = rerankRejectedDetail.compliance_suggestions[0]
  assert.notEqual(rerankRejectedSuggestion.id, forgedSuggestion.id)
  const rerankError = rerankRejectedSuggestion.rerank_error
  assert.deepEqual([rerankRejectedSuggestion.rerank_status, rerankRejectedSuggestion.retrieval_snapshot.rerank_status, rerankError], ['rejected', 'rejected', '重排结果引用了候选之外的证据：evidence:00000000-0000-0000-0000-000000000000'], 'the rerank validation must reject the whole result and name the unknown evidence id')
  assert.ok(rerankRejectedSuggestion.retrieval_snapshot.candidates.every(candidate => candidate.rerank_rank === null && candidate.reason === null), 'a rejected rerank must leave no rerank rank or note behind')
  assert.ok(rerankRejectedSuggestion.retrieval_snapshot.candidates.some(candidate => candidate.ref === `evidence:${forgedRerankEvidence.id}`), 'the evidence carrying the marker must be among the candidates')
  assert.deepEqual(rerankRejectedSuggestion.retrieval_snapshot.candidates.map(candidate => candidate.fused_rank), rerankRejectedSuggestion.retrieval_snapshot.candidates.map((candidate, index) => index + 1), 'a rejected rerank must keep the candidates in fused order')
  const rerankRejectedCard = suggestionDrawer.locator('.compliance-card').first()
  await rerankRejectedCard.locator('.compliance-evidence-title small').filter({ hasText: 'LLM 重排已拒收' }).waitFor({ timeout: 15000 })
  assert.equal(await rerankRejectedCard.locator('.rerank-pill').count(), 0, 'a rejected rerank must not show any rerank rank')
  assert.equal(await rerankRejectedCard.locator('.rerank-reason').count(), 0, 'a rejected rerank must not show the notes of a rerank that was not applied')
  assert.ok((await rerankRejectedCard.innerText()).includes(`重排没有采用：${rerankError}。下面按融合排序列出。`), `the card must say that the rerank was not used and why: ${await rerankRejectedCard.innerText()}`)
  const fusedOrder = await rerankRejectedCard.locator('.evidence-candidate .rank-pills').evaluateAll(elements => elements.map(element => Number(/融合 #(\d+)/.exec(element.textContent)[1])))
  assert.deepEqual(fusedOrder, fusedOrder.map((_, index) => index + 1), `the evidence must be listed in fused order after a rejected rerank: ${fusedOrder}`)

  // I7b. 取消建议任务：勾上重排再生成（两次模型调用，假模型每次等 1.2 秒），任务一出来就点"取消建议任务"。
  // 进行中的任务是协作式取消：在途的那次调用照实计数，下一次调用之前停下，不写入任何建议，需求不变；状态行留着，写明已取消。
  const cancelGenerated = await generateSuggestions(suggestionPanel, true)
  assert.equal(cancelGenerated.status, 201, 'a new job must be created although this requirement already has finished jobs with the same rerank option')
  assert.deepEqual([cancelGenerated.job.units_total, cancelGenerated.job.status], [2, 'queued'])
  const cancelLine = suggestionPanel.locator('.compliance-job')
  await cancelLine.getByRole('button', { name: '取消建议任务', exact: true }).waitFor()
  const suggestionCancelSent = page2.waitForResponse(response => response.url().includes(`/analysis/jobs/${cancelGenerated.job.id}/cancel`) && response.request().method() === 'POST')
  await cancelLine.getByRole('button', { name: '取消建议任务', exact: true }).click()
  const suggestionCancelResponse = await suggestionCancelSent
  const suggestionCancelText = await suggestionCancelResponse.text()
  assert.equal(suggestionCancelResponse.status(), 200, `cancelling a running compliance job must be accepted: ${suggestionCancelText}`)
  const cancelledJob = await waitJob(cancelGenerated.job.id, ['cancelled', 'needs_review', 'failed'])
  assert.equal(cancelledJob.status, 'cancelled', `the compliance job was not cancelled: ${JSON.stringify(cancelledJob)}`)
  assert.deepEqual([cancelledJob.cancel_requested, cancelledJob.result], [true, null])
  assert.ok(cancelledJob.llm_calls <= cancelledJob.units_total, `a cancelled job must not report more model calls than it planned: ${JSON.stringify(cancelledJob)}`)
  const afterCancelDetail = await getJson(`/api/requirements/${forgedTarget.id}`)
  assert.deepEqual([afterCancelDetail.compliance_suggestions.length, afterCancelDetail.requirement.revision, afterCancelDetail.requirement.compliance_status], [rerankRejectedDetail.compliance_suggestions.length, forgedTarget.revision, 'unknown'], 'a cancelled job must write no suggestion and leave the requirement untouched')
  // 界面每 1.5 秒读一次任务：到终态后状态行还在（这次任务没有产出建议），写明已取消、真实的调用次数，取消按钮收起。
  await cancelLine.getByText('已取消', { exact: true }).waitFor({ timeout: 15000 })
  await cancelLine.getByText('任务已取消，没有写入任何建议。', { exact: true }).waitFor()
  const cancelLineText = await cancelLine.innerText()
  assert.match(cancelLineText, new RegExp(`模型调用 ${cancelledJob.llm_calls} 次（计划最多 2 次）`), `the line must show the real call counts of the cancelled job: ${cancelLineText}`)
  assert.doesNotMatch(cancelLineText, /\d\s*[%％]/, `the cancelled job shows a percentage: ${cancelLineText}`)
  assert.equal(await cancelLine.getByRole('button', { name: '取消建议任务', exact: true }).count(), 0, 'a job that has ended can no longer be cancelled')
  await closeRequirement2(suggestionDrawer)
  // 总览的"最近活动"（复审第 8 条）：取消的是符合性任务，它的 units_total 是计划的调用上限，不是单元数。摘要写真实的模型调用次数，不写"已处理 x / y 单元"。
  // 总览的数据在页面加载时读一次，取消任务不会让它刷新：重新加载页面再读（最新 6 条里只有这一条取消记录）。
  await page2.reload()
  await page2.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  const complianceCancelRow = page2.locator('.activity-row').filter({ hasText: '分析任务已取消' }).first()
  await complianceCancelRow.waitFor()
  const complianceCancelText = await complianceCancelRow.innerText()
  assert.ok(complianceCancelText.includes(`用户取消 · 模型调用 ${cancelledJob.llm_calls} 次`), `the overview must write the model calls of a cancelled compliance job, not a unit count: ${complianceCancelText}`)
  assert.doesNotMatch(complianceCancelText, /单元/, `a cancelled compliance job has no units to count: ${complianceCancelText}`)
  await openDocuments()

  // I8. 撤销第一条证据：引用它的已接受建议显示"所依赖的证据已失效"，需求带"需复核"并写明原因；正式符合性不自动改。
  const revokeResponse = await postJson(`/api/evidence/${productData.id}/revoke`, { reason: '产品数据表已更新为新一版' })
  const revokeText = await revokeResponse.text()
  assert.equal(revokeResponse.status, 200, revokeText)
  assert.ok(JSON.parse(revokeText).revoked_at, 'revoking must return the evidence with revoked_at set')
  const invalidatedDetail = await getJson(`/api/requirements/${complianceTarget.id}`)
  const acceptedSuggestion = invalidatedDetail.compliance_suggestions.find(item => item.id === partialSuggestion.id)
  assert.ok(acceptedSuggestion.invalidated_at, 'revoking cited evidence must invalidate the accepted suggestion')
  assert.deepEqual([acceptedSuggestion.decision, invalidatedDetail.requirement.compliance_status, invalidatedDetail.requirement.needs_review, invalidatedDetail.requirement.review_reason], ['accepted', 'partial', true, '符合性结论依赖的证据已失效，请重新判断'], 'invalidated evidence flags the requirement for review without changing its compliance')
  assert.ok(invalidatedDetail.audits.some(event => event.action === 'compliance_suggestion_invalidated'), 'revoking cited evidence must be audited')
  // 撤销是脚本直接改接口做的：页面手里的需求还是旧状态（没有"需复核"标记）。重新加载页面再打开抽屉。
  await page2.reload()
  await page2.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  suggestionDrawer = await openRequirement2(complianceTarget)
  const invalidatedCard = suggestionDrawer.locator('.compliance-card').filter({ has: page2.locator('.compliance-decision', { hasText: '已接受' }) })
  await invalidatedCard.locator('.compliance-invalidated').waitFor({ timeout: 15000 })
  assert.match(await invalidatedCard.locator('.compliance-invalidated').innerText(), /所依赖的证据已失效/)
  assert.equal(await invalidatedCard.getByRole('button', { name: '接受建议', exact: true }).count(), 0)
  await suggestionDrawer.locator('.review-flag').filter({ hasText: '符合性结论依赖的证据已失效，请重新判断' }).waitFor()
  assert.equal(await suggestionDrawer.locator('.drawer-badges .review-tag').innerText(), '需复核')
  // 撤销的是哪一条证据，在失效的卡片上要认得出来（复审第 3 条）：接口按读取这一刻给出 unusable_evidence；证据列表把这一条标出来，
  // 适用性写成"生成时可用；现在：…"，标题里的"可用"条数写明是生成时的。每条引用了它的建议都报出它，没引用的不报。
  for (const item of invalidatedDetail.compliance_suggestions) {
    const citesRevoked = item.evidence_links.some(link => link.ref === `evidence:${productData.id}`)
    assert.deepEqual(item.unusable_evidence, citesRevoked ? [{ ref: `evidence:${productData.id}`, reason: '证据已撤销，不能作为依据' }] : [], `unusable_evidence must name exactly the cited evidence that can no longer be used: ${item.id}`)
  }
  const invalidatedListText = await invalidatedCard.locator('.compliance-evidence').innerText()
  for (const expected of ['检索到的证据（3 条，生成时 1 条可用，其中 1 条现已不能作为依据）', 'S13-240 产品数据表', '生成时可用；现在：证据已撤销，不能作为依据']) {
    assert.ok(invalidatedListText.includes(expected), `the evidence list of the invalidated card must say "${expected}": ${invalidatedListText}`)
  }
  assert.equal(await invalidatedCard.locator('.evidence-candidate[data-unusable="true"]').count(), 1, 'exactly the revoked evidence item is marked as unusable now')
  const revokedRow = invalidatedCard.locator('.evidence-candidate[data-unusable="true"]')
  assert.match(await revokedRow.innerText(), /已引用[\s\S]*现已不能作为依据/, `the revoked evidence must keep 已引用 and be marked as unusable now: ${await revokedRow.innerText()}`)
  // 上面那行"所依赖的证据已失效"之外不再重复一条警告：失效的建议只标证据。
  assert.equal(await invalidatedCard.locator('.compliance-warning').count(), 0)
  await revokedRow.scrollIntoViewIfNeeded()
  await page2.screenshot({ path: path.join(output, 'compliance-invalidated-evidence.png') })
  // 撤销之后重新生成：检索不再返回这条证据，新建议的快照里没有它。
  suggestionPanel = suggestionPanelOf(suggestionDrawer)
  const afterRevokeGenerated = await generateSuggestions(suggestionPanel, false)
  await finishSuggestionJob(afterRevokeGenerated.job)
  const afterRevokeDetail = await getJson(`/api/requirements/${complianceTarget.id}`)
  const snapshotRefs = afterRevokeDetail.compliance_suggestions[0].retrieval_snapshot.candidates.map(candidate => candidate.ref)
  assert.ok(snapshotRefs.length > 0 && !snapshotRefs.includes(`evidence:${productData.id}`), `a revoked evidence item must no longer be retrieved: ${JSON.stringify(snapshotRefs)}`)
  // 界面每 1.5 秒读一次任务：任务结束后状态行收起，最新的卡片就是这次生成的建议（截图要截到这个定下来的状态，不是轮询间隙里的"进行中"）。
  await suggestionDrawer.locator('.compliance-job').waitFor({ state: 'detached', timeout: 15000 })
  await suggestionDrawer.locator(`.compliance-card[data-suggestion-id="${afterRevokeDetail.compliance_suggestions[0].id}"]`).waitFor({ timeout: 15000 })
  assert.equal(await suggestionDrawer.locator('.compliance-job').count(), 0, 'the job line must collapse once the job has produced its suggestion')
  await suggestionDrawer.locator('.compliance-panel').scrollIntoViewIfNeeded()
  await page2.screenshot({ path: path.join(output, 'compliance-panel-desktop.png') })
  await closeRequirement2(suggestionDrawer)
  // 失效的审计写明是哪几条证据（evidence_refs），总览的"最近活动"把它们列出来（复审第 3 条）。重新加载页面读到最新的活动。
  const invalidationAudits = invalidatedDetail.audits.filter(event => event.action === 'compliance_suggestion_invalidated')
  assert.ok(invalidationAudits.length > 0 && invalidationAudits.every(event => JSON.parse(event.detail).evidence_refs?.[0] === `evidence:${productData.id}`), `every invalidation audit must name the evidence it is about: ${JSON.stringify(invalidationAudits)}`)
  await page2.reload()
  await page2.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  const invalidatedRows = page2.locator('.activity-row').filter({ hasText: '符合性建议已失效' })
  // 总览只显示最新 6 条：至少要有一条失效记录还在其中，显示出来的每一条都写出是哪条证据。
  const invalidatedRowTexts = await invalidatedRows.allInnerTexts()
  assert.ok(invalidatedRowTexts.length > 0 && invalidatedRowTexts.length <= invalidationAudits.length, `the overview must list the invalidations that are still among the latest six: ${JSON.stringify(invalidatedRowTexts)}`)
  for (const text of invalidatedRowTexts) {
    assert.ok(text.includes('所依赖的证据已失效') && text.includes(`证据：证据 ${shortIdOf(productData.id)}`), `the overview must name the evidence an invalidation is about: ${text}`)
  }
  await openDocuments()

  // I8c. 需求详情读不到时不能停在"正在读取"（复审第 5 条）。另开一个页面，让这条需求的详情接口先回一次 500：
  // 抽屉里的来源块和符合性建议面板都写出原因并给出重试，不说"正在读取"，也不说"还没有生成过"（这条需求其实有建议）。
  // 接口恢复后点重试读到真实的详情。这一次 500 是故意造的，只记在这个页面自己的记录里。
  const failedDetailPage = await browser.newPage({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 1 })
  const failedDetailStage = watchPage(failedDetailPage)
  const failedDetailMessage = '验收模拟：需求详情暂时读不到'
  await failedDetailPage.route(`**/api/requirements/${complianceTarget.id}`, route => route.fulfill({ status: 500, contentType: 'application/json', body: JSON.stringify({ detail: failedDetailMessage }) }), { times: 1 })
  await failedDetailPage.goto(base)
  await failedDetailPage.getByRole('button', { name: '需求评审', exact: true }).click()
  await failedDetailPage.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  await failedDetailPage.getByLabel('筛选需求').fill(complianceTarget.original_text.slice(0, 16))
  await failedDetailPage.getByRole('button', { name: `评审需求 ${shortIdOf(complianceTarget.id)}`, exact: true }).click()
  const failedDetailDialog = failedDetailPage.getByRole('dialog', { name: `需求 ${requirementLabel(complianceTarget.id)} 评审详情`, exact: true })
  await failedDetailDialog.waitFor()
  const failedDetailPanel = suggestionPanelOf(failedDetailDialog)
  await failedDetailPanel.getByRole('alert').filter({ hasText: `读取需求详情失败：${failedDetailMessage}。符合性建议暂时无法显示。` }).waitFor({ timeout: 15000 })
  const failedDetailText = await failedDetailDialog.innerText()
  assert.ok(failedDetailText.includes(`需求详情读取失败：${failedDetailMessage}`), `the drawer must say why the detail could not be read: ${failedDetailText}`)
  for (const forbidden of ['正在读取符合性建议…', '正在加载来源块…', '还没有生成过符合性建议。']) {
    assert.ok(!failedDetailText.includes(forbidden), `a failed read must not read as "${forbidden}": ${failedDetailText}`)
  }
  assert.deepEqual(await failedDetailPanel.getByRole('alert').allInnerTexts(), [`读取需求详情失败：${failedDetailMessage}。符合性建议暂时无法显示。`])
  assert.deepEqual(
    await failedDetailDialog.getByRole('button', { name: '重试', exact: true }).evaluateAll(buttons => buttons.map(button => button.closest('.loading-line, .compliance-load-failed')?.className)),
    ['loading-line', 'compliance-load-failed'],
    'both the source-block line and the suggestion panel must offer the retry',
  )
  await failedDetailPage.screenshot({ path: path.join(output, 'requirement-detail-read-failed.png') })
  // 面板在自己的滚动位置上再截一张：错误与重试按钮要能在截图上看到。
  await failedDetailPanel.locator('.compliance-load-failed').scrollIntoViewIfNeeded()
  await failedDetailPage.screenshot({ path: path.join(output, 'requirement-detail-read-failed-panel.png') })
  await failedDetailPanel.getByRole('button', { name: '重试', exact: true }).click()
  await failedDetailPanel.locator('.compliance-card').first().waitFor({ timeout: 15000 })
  assert.equal(await failedDetailPanel.locator('.compliance-card').count(), afterRevokeDetail.compliance_suggestions.length, 'the retry must load the real suggestions')
  const recoveredDetailText = await failedDetailDialog.innerText()
  assert.ok(!recoveredDetailText.includes(failedDetailMessage) && recoveredDetailText.includes('来源块 ·'), `after the retry the drawer must show the detail instead of the failure: ${recoveredDetailText}`)
  assert.deepEqual(failedDetailStage.badResponses, [`500 ${base}/api/requirements/${complianceTarget.id}`], 'the induced 500 must be the only failed response of that page')
  for (const text of failedDetailStage.errors) assert.match(text, /500/, `unexpected console error on the page with the induced failure: ${text}`)
  await failedDetailPage.close()


  console.log('PASS: review fixes: with no candidate the evidence block still renders (0 条, why the vector path was empty); the overview writes a cancelled compliance job as 用户取消 · 模型调用 N 次, never as units; a revoked evidence item is named on the invalidated card (marked row, 生成时可用；现在：…, the usable count marked as at generation time) and in the audit trail (证据 …); a failed read of the requirement detail shows the reason and a retry instead of 正在读取 (in the drawer and in the panel) and the retry loads the real suggestions')

  // I8b. 重建索引现在连未撤销的证据条目一起重建：模块页的结果写出两种条数，证据的条数与接口里未撤销的证据一致。
  const activeEvidence = (await getJson('/api/evidence')).items
  assert.ok(activeEvidence.length > 0, 'this step needs evidence items for the reindex to count')
  await page2.getByRole('button', { name: '模块与接入', exact: true }).click()
  await page2.getByRole('heading', { name: '模块与接入', exact: true }).waitFor()
  page2.once('dialog', dialog => dialog.accept())
  const reindexSent = page2.waitForResponse(response => response.url().endsWith('/api/settings/embedding/reindex') && response.request().method() === 'POST')
  await page2.getByRole('button', { name: '重建当前模型索引' }).click()
  const reindexResponse = await reindexSent
  const reindexBody = await reindexResponse.json()
  assert.deepEqual([reindexResponse.status(), reindexBody.ok, reindexBody.evidence_count], [200, true, activeEvidence.length], `reindexing must report the evidence it rebuilt: ${JSON.stringify(reindexBody)}`)
  await page2.locator('.test-success').filter({ hasText: `已使用 local-hash-v1 重建 ${reindexBody.count} 条需求、${activeEvidence.length} 条证据的索引` }).waitFor({ timeout: 15000 })
  await page2.locator('.toast').getByText(`向量索引已原子替换：${reindexBody.count} 条需求、${activeEvidence.length} 条证据`, { exact: true }).waitFor()
  await page2.locator('.toast').getByRole('button', { name: '关闭提示' }).click()

  // I9. 检索页的 LLM 重排：带重排的检索返回 202 和未重排的结果；任务结束后按重排名次调顺序，行上有名次和模型给的适用性说明。
  await page2.getByRole('button', { name: '混合检索', exact: true }).click()
  await page2.getByRole('heading', { name: '混合检索' }).waitFor()
  await page2.getByRole('textbox', { name: '检索需求' }).fill('套管爬电比距')
  await Promise.all([
    page2.waitForResponse(response => response.url().endsWith('/api/search') && response.request().method() === 'POST'),
    page2.getByRole('button', { name: '检索', exact: true }).click(),
  ])
  await page2.locator('.search-result').first().waitFor()
  // 重排之前记下每一行的需求编号：假模型把候选倒序返回，重排之后第一行应是原来排在最后的那一条。
  const searchOrderBefore = await page2.locator('.search-result .result-meta > span:first-of-type').allInnerTexts()
  assert.ok(searchOrderBefore.length >= 2, `this step needs at least two search results, got ${searchOrderBefore.length}`)
  const resultTexts = await page2.locator('.search-result').allInnerTexts()
  assert.ok(resultTexts.some(text => /关键词 #\d+/.test(text) && /向量 #\d+/.test(text)), 'this step needs a result with both a keyword and a vector rank')
  const rerankSent = page2.waitForResponse(response => response.url().endsWith('/api/search') && response.request().method() === 'POST')
  await page2.getByRole('button', { name: 'LLM 重排', exact: true }).click()
  const searchRerankResponse = await rerankSent
  const searchRerankText = await searchRerankResponse.text()
  assert.equal(searchRerankResponse.status(), 202, searchRerankText)
  const searchRerank = JSON.parse(searchRerankText)
  assert.deepEqual([searchRerank.items.length, Object.keys(searchRerank).sort()], [searchOrderBefore.length, ['embedding', 'items', 'job_id', 'mode', 'query', 'warning']])
  const searchRerankJob = await waitJob(searchRerank.job_id, ['needs_review', 'failed'])
  assert.equal(searchRerankJob.status, 'needs_review', JSON.stringify(searchRerankJob))
  assert.deepEqual([searchRerankJob.job_type, searchRerankJob.document_id, searchRerankJob.requirement_id, searchRerankJob.llm_calls, searchRerankJob.result.rerank_status], ['rerank', null, null, 1, 'applied'])
  // 界面每 1.5 秒读一次任务；重排已应用后行上出现重排名次与说明。
  await page2.locator('.search-result .rerank-pill').first().waitFor({ timeout: 15000 })
  const searchOrderAfter = await page2.locator('.search-result .result-meta > span:first-of-type').allInnerTexts()
  assert.equal(searchOrderAfter.length, searchOrderBefore.length)
  assert.equal(searchOrderAfter[0], searchOrderBefore[searchOrderBefore.length - 1], `after the rerank the first row must be the one that was last before (the fake model reverses the candidates): ${JSON.stringify({ searchOrderBefore, searchOrderAfter })}`)
  assert.deepEqual([...searchOrderAfter].sort(), [...searchOrderBefore].sort(), 'the rerank must only reorder the results')
  const firstResult = page2.locator('.search-result').first()
  assert.match(await firstResult.innerText(), /LLM 重排 #1/)
  assert.match(await firstResult.locator('.rerank-line').innerText(), /^LLM：适用 · 假模型/, 'the row must show the applicability note the model gave')
  assert.equal(await page2.locator('.search-result .rerank-pill').count(), searchOrderBefore.length)
  // 没有百分比或进度条：重排只显示真实的任务状态。
  const rerankStatusText = await page2.locator('.rerank-status-area').innerText()
  assert.doesNotMatch(rerankStatusText, /\d\s*[%％]/, `the rerank status shows a percentage: ${rerankStatusText}`)
  assert.ok(rerankStatusText.includes('LLM 重排已应用'), `the page must say that the rerank was applied: ${rerankStatusText}`)
  assert.equal(await page2.locator('[role="progressbar"], progress').count(), 0, 'a progress bar is rendered: rerank progress must not be shown as a bar or a percentage')
  assert.equal(await page2.getByRole('button', { name: '取消重排', exact: true }).count(), 0)
  await page2.screenshot({ path: path.join(output, 'search-rerank.png'), fullPage: true })

  // I9b. 检索页的重排被拒收：假模型在候选正文里看到"（伪造重排）"时多返回一个不存在的证据 ID，重排校验整份拒收。
  // 界面如实说明没有采用重排和原因，结果保持原排序，行上没有任何重排名次。带标记句的文档由脚本自己编，这一步结束后删掉。
  const forgedRerankName = '浏览器验收-伪造重排.txt'
  const forgedRerankLine = '套管爬电比距第 003 项：套管应满足第 003 组技术要求，并提供对应的出厂试验记录与合格证明（伪造重排）。'
  const uploadForm = new FormData()
  uploadForm.append('file', new Blob([forgedRerankLine], { type: 'text/plain' }), forgedRerankName)
  uploadForm.append('mode', 'hybrid')
  const forgedUpload = await fetch(`${base}/api/documents`, { method: 'POST', body: uploadForm })
  const forgedUploadText = await forgedUpload.text()
  assert.equal(forgedUpload.status, 201, `uploading ${forgedRerankName} failed: ${forgedUploadText}`)
  const forgedRerankDoc = JSON.parse(forgedUploadText)
  const forgedRerankJob = await waitJob(forgedRerankDoc.job.id, ['needs_review', 'failed'])
  assert.equal(forgedRerankJob.status, 'needs_review', `the extraction of ${forgedRerankName} did not finish: ${JSON.stringify(forgedRerankJob)}`)
  const forgedRerankRequirements = (await getJson('/api/requirements')).items.filter(item => item.document_id === forgedRerankDoc.id)
  assert.deepEqual(forgedRerankRequirements.map(item => item.original_text.includes('（伪造重排）')), [true], `${forgedRerankName} must yield exactly one requirement carrying the marker: ${JSON.stringify(forgedRerankRequirements.map(item => item.original_text))}`)
  await page2.getByRole('textbox', { name: '检索需求' }).fill('伪造重排')
  await Promise.all([
    page2.waitForResponse(response => response.url().endsWith('/api/search') && response.request().method() === 'POST'),
    page2.getByRole('button', { name: '检索', exact: true }).click(),
  ])
  // 关键词路只命中这一条带标记的需求（库里别的需求都没有这两个词），所以它一定在前 12 条里。
  const forgedRerankRow = page2.locator('.search-result').filter({ hasText: `REQ-${shortIdOf(forgedRerankRequirements[0].id)}` })
  await forgedRerankRow.waitFor({ timeout: 15000 })
  const rejectedOrderBefore = await page2.locator('.search-result .result-meta > span:first-of-type').allInnerTexts()
  const searchRejectSent = page2.waitForResponse(response => response.url().endsWith('/api/search') && response.request().method() === 'POST')
  await page2.getByRole('button', { name: 'LLM 重排', exact: true }).click()
  const searchRejectResponse = await searchRejectSent
  const searchRejectText = await searchRejectResponse.text()
  assert.equal(searchRejectResponse.status(), 202, searchRejectText)
  const searchRejectJob = await waitJob(JSON.parse(searchRejectText).job_id, ['needs_review', 'failed'])
  assert.equal(searchRejectJob.status, 'needs_review', JSON.stringify(searchRejectJob))
  assert.deepEqual([searchRejectJob.llm_calls, searchRejectJob.result.rerank_status, searchRejectJob.result.items, searchRejectJob.result.rerank_error], [1, 'rejected', [], '重排结果引用了候选之外的证据：evidence:00000000-0000-0000-0000-000000000000'], 'the rerank validation must reject the whole result and name the unknown evidence id')
  // 界面每 1.5 秒读一次任务：重排被拒收后出现说明，行序不变，没有任何重排名次，也不说"已应用"。
  const rejectedBanner = page2.locator('.warning-banner').filter({ hasText: 'LLM 重排的结果没有通过校验' })
  await rejectedBanner.waitFor({ timeout: 15000 })
  assert.equal(await rejectedBanner.innerText().then(text => text.trim()), `LLM 重排的结果没有通过校验：${searchRejectJob.result.rerank_error}；已保留原排序`)
  assert.equal(await page2.locator('.search-result .rerank-pill').count(), 0, 'a rejected rerank must not label any row with a rerank rank')
  assert.deepEqual(await page2.locator('.search-result .result-meta > span:first-of-type').allInnerTexts(), rejectedOrderBefore, 'a rejected rerank must leave the result order as it was')
  const rejectedStatusText = await page2.locator('.rerank-status-area').innerText()
  assert.ok(!rejectedStatusText.includes('已应用') && !/\d\s*[%％]/.test(rejectedStatusText), `the rerank status must not claim success or a percentage after a rejected rerank: ${rejectedStatusText}`)
  await page2.screenshot({ path: path.join(output, 'search-rerank-rejected.png') })
  // 这份文档只用来构造这一步：删掉它，库回到这一步之前的样子。
  const forgedDelete = await fetch(`${base}/api/documents/${forgedRerankDoc.id}`, { method: 'DELETE' })
  assert.equal(forgedDelete.status, 200, `deleting ${forgedRerankName} failed: ${await forgedDelete.text()}`)

  // I9c. 取消重排：重排只有一次模型调用（假模型等 1.2 秒），任务一出来就点"取消重排"。进行中的任务在这次调用返回之后、写入结果之前停下：
  // 界面写明已取消、结果保持原排序，取消按钮收起，行上没有任何重排名次。
  await Promise.all([
    page2.waitForResponse(response => response.url().endsWith('/api/search') && response.request().method() === 'POST'),
    page2.getByRole('button', { name: '检索', exact: true }).click(),
  ])
  await page2.locator('.search-result').first().waitFor()
  const cancelOrderBefore = await page2.locator('.search-result .result-meta > span:first-of-type').allInnerTexts()
  const rerankCancelCreated = page2.waitForResponse(response => response.url().endsWith('/api/search') && response.request().method() === 'POST')
  await page2.getByRole('button', { name: 'LLM 重排', exact: true }).click()
  const rerankCancelCreateResponse = await rerankCancelCreated
  assert.equal(rerankCancelCreateResponse.status(), 202, 'a rerank job must be created although earlier rerank jobs of the same query exist')
  const rerankCancelJobId = JSON.parse(await rerankCancelCreateResponse.text()).job_id
  const rerankCancelSent = page2.waitForResponse(response => response.url().includes(`/analysis/jobs/${rerankCancelJobId}/cancel`) && response.request().method() === 'POST')
  await page2.getByRole('button', { name: '取消重排', exact: true }).click()
  const rerankCancelResponse = await rerankCancelSent
  assert.equal(rerankCancelResponse.status(), 200, `cancelling a running rerank job must be accepted: ${await rerankCancelResponse.text()}`)
  const rerankCancelledJob = await waitJob(rerankCancelJobId, ['cancelled', 'needs_review', 'failed'])
  assert.deepEqual([rerankCancelledJob.status, rerankCancelledJob.cancel_requested, rerankCancelledJob.result], ['cancelled', true, null], `the rerank job was not cancelled: ${JSON.stringify(rerankCancelledJob)}`)
  await page2.getByText('LLM 重排已取消，结果保持原排序。', { exact: true }).waitFor({ timeout: 15000 })
  assert.equal(await page2.getByRole('button', { name: '取消重排', exact: true }).count(), 0, 'a rerank job that has ended can no longer be cancelled')
  assert.equal(await page2.locator('.search-result .rerank-pill').count(), 0, 'a cancelled rerank must not label any row with a rerank rank')
  assert.deepEqual(await page2.locator('.search-result .result-meta > span:first-of-type').allInnerTexts(), cancelOrderBefore, 'a cancelled rerank must leave the result order as it was')
  // 总览里取消的重排任务同样写模型调用次数（它计划的调用上限是 1），不写"已处理 x / y 单元"。重新加载页面读到最新的活动。
  await page2.reload()
  await page2.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  const rerankCancelRow = page2.locator('.activity-row').filter({ hasText: '分析任务已取消' }).first()
  const rerankCancelText = await rerankCancelRow.innerText()
  assert.ok(rerankCancelText.includes(`用户取消 · 模型调用 ${rerankCancelledJob.llm_calls} 次`), `the overview must write the model calls of a cancelled rerank job, not a unit count: ${rerankCancelText}`)
  assert.doesNotMatch(rerankCancelText, /单元/, `a cancelled rerank job has no units to count: ${rerankCancelText}`)

  // I10. 接口层（不经页面）：非法 kind 422、撤销两次 409、驳回原因为空 422、不存在的需求 404、非法 status 422。
  const badKind = await postJson('/api/evidence', { kind: 'not_a_kind', title: '接口验收', content: '接口验收', source_ref: '接口验收' })
  assert.deepEqual([badKind.status, Array.isArray((await badKind.json()).detail)], [422, true], 'an unknown evidence kind must be refused with a validation error')
  const revokeAgain = await postJson(`/api/evidence/${productData.id}/revoke`, { reason: '再撤销一次' })
  assert.equal(revokeAgain.status, 409, 'revoking an already revoked evidence item must be refused')
  const blankReject = await postJson(`/api/requirements/${forgedTarget.id}/suggestions/${forgedSuggestion.id}/reject`, { reason: '   ' })
  assert.equal(blankReject.status, 422, 'rejecting a suggestion without a reason must be refused')
  const missingRequirement = await fetch(`${base}/api/requirements/00000000-0000-0000-0000-000000000000`)
  assert.equal(missingRequirement.status, 404, 'reading a requirement that does not exist must be 404')
  const badStatus = await postJson(`/api/requirements/${forgedTarget.id}/suggestions/${forgedSuggestion.id}/accept`, { status: 'probably' })
  assert.deepEqual([badStatus.status, Array.isArray((await badStatus.json()).detail)], [422, true], 'a status outside the four values must be refused')

  // I11. 375px 宽度下打开带建议面板的抽屉：抽屉的滚动区与整页都不横向溢出。之后关掉抽屉、回到文档中心、视口恢复 1440x1000（下一节直接用上传步骤）。
  await page2.setViewportSize({ width: 375, height: 812 })
  await page2.getByRole('button', { name: '打开导航' }).click()
  await page2.locator('.mobile-sidebar').getByRole('button', { name: '需求评审' }).click()
  await page2.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  await page2.getByLabel('筛选需求').fill(complianceTarget.original_text.slice(0, 16))
  await page2.getByRole('button', { name: `评审需求 ${shortIdOf(complianceTarget.id)}`, exact: true }).click()
  const mobileSuggestionDrawer = requirementDialog2(complianceTarget)
  await mobileSuggestionDrawer.locator('.compliance-card').first().waitFor()
  await mobileSuggestionDrawer.locator('.evidence-candidate').first().waitFor()
  assert.equal(await mobileSuggestionDrawer.locator('.drawer-scroll').evaluate(element => element.scrollWidth <= element.clientWidth), true, 'the suggestion panel makes the drawer overflow horizontally on a phone')
  await assertNoPageOverflow(page2, 'Mobile requirement drawer with the suggestion panel')
  // 截图前把第一条证据滚到可见处：手机上证据卡、来源与名次标签的实际排布要能从截图上看出来（截图不截整页，只看得到抽屉的可视区）。
  const mobileEvidence = mobileSuggestionDrawer.locator('.evidence-candidate').first()
  await mobileEvidence.scrollIntoViewIfNeeded()
  await mobileEvidence.locator('.rank-pills').waitFor()
  assert.equal(await mobileEvidence.evaluate(element => { const box = element.getBoundingClientRect(); return box.left >= 0 && box.right <= window.innerWidth }), true, 'an evidence card sticks out of the phone screen')
  assert.equal(await mobileSuggestionDrawer.locator('.drawer-scroll').evaluate(element => element.scrollWidth <= element.clientWidth), true, 'the evidence cards make the drawer overflow horizontally on a phone')
  await page2.screenshot({ path: path.join(output, 'compliance-panel-mobile.png') })
  await closeRequirement2(mobileSuggestionDrawer)
  await page2.getByLabel('筛选需求').fill('')
  await openDocuments()
  console.log('PASS: compliance suggestions: with nothing approved and no evidence the job makes 0 model calls and the card says 待判断 / 未检索到可用的证据 with only 确认证据不足; 确认证据不足 sends an empty body, marks the suggestion 已接受 and keeps the compliance unknown, so the requirement still cannot be approved; after three evidence items are recorded the suggestion is 部分符合 and the evidence list counts 3 with 1 usable, giving type, source, scope, both dates and the keyword/vector/fused ranks of each, the reasons of the two unusable ones and 已引用 on the cited one')
  console.log('PASS: compliance suggestions: 接受建议 opens the five controls prefilled from the suggestion with the suggested status; 确认接受建议 sends only the note and the deviation the person changed, makes the requirement 部分符合 at revision +1 with a compliance_suggestion_accepted audit that records the model value and the human value, and the badge, the card and the review form show the effective values at once; the panel is scrolled back into view after the drawer remounts; 保存评审 with the same compliance keeps the suggestion accepted, while a manual compliance change marks it 已取代 and names it in the audit')
  console.log('PASS: compliance suggestions: 启用 LLM 重排 makes two model calls and the cited evidence shows its rerank rank and the model\'s note; 驳回建议 needs a reason and leaves the requirement and the earlier acceptance untouched; the overview audit trail names the acceptance (with the overridden field as model value → human value) and the rejection in Chinese')
  console.log('PASS: compliance suggestions: an approved requirement is retrieved as 历史需求 evidence for another requirement: the snapshot carries its source, scope, revision and approval time as the effective date, it is cited with its text, and its row shows all of it with the approval time in local time')
  console.log('PASS: compliance suggestions: a forged evidence id is stopped by gate C (建议被校验门拒收, no 接受建议, accept is 409); a rerank that names an evidence id outside the candidates is rejected as a whole (LLM 重排已拒收 with the reason, no rerank rank, the fused order kept); 取消建议任务 stops a running job (已取消 with its real call count against the planned maximum, no suggestion written, the requirement untouched) and the cancel button is gone once it has ended; revoking cited evidence marks the accepted suggestion 所依赖的证据已失效, flags the requirement 需复核 without changing its compliance and removes the item from later snapshots')
  console.log('PASS: search rerank: POST /api/search with rerank answers 202, the rerank job makes one model call and the rows get LLM 重排 #n with the model\'s note, the former last row first; a rerank that fails validation is reported with its reason and the rows keep their order and get no rerank rank; 取消重排 stops a running rerank job before any result is written (已取消, the order kept), and the overview audit trail writes the cancelled rerank job as 用户取消 · 模型调用 N 次; no percentage or progress bar')
  console.log('PASS: compliance suggestions: the API refuses an unknown evidence kind (422), a second revoke (409), a blank rejection reason (422), a missing requirement (404) and a status outside the four values (422); the drawer with the panel fits a phone')
  console.log('PASS: modules: 重建索引 now rebuilds the evidence items too and its result names both counts (已使用 … 重建 N 条需求、M 条证据的索引), matching the evidence_count of the API')

  // H. 重跑差异：同一份文档先按规则通道分析（基线），批准其中一条，再建一个仅 LLM 的任务（目标），然后对比最近两次分析。
  // 样例由脚本自己生成，不读 server/data：假模型只对带标记的句子做对应的事——改述、标注不确定、伪造一个参数单位、伪造一个标准号。
  // 带"（伪造标准）"的那一行不含规则触发词（应、必须、满足、提供……），所以规则通道抽不到它，否则"移除"会变成两条；这段文字不要改写。
  const diffName = '浏览器验收-差异.txt'
  const diffSample = [
    '差异验收文档，以下每一行是一条独立的技术要求。',
    '变压器应按国家标准完成例行试验，并提供完整的试验报告。',
    '设备应在交付前完成例行试验（改述标记）。',
    '短路阻抗：12 %，应符合 GB 1094.1-2013 的要求。',
    '质保期应不少于 36 个月。',
    '额定容量：240 MVA（不确定标记）。',
    '额定电流：1250 A（伪造参数）。',
    '认证依据：按国家标准执行（伪造标准）。',
  ].join('\n')
  const diffDoc = await uploadThroughUi(page2, diffName, diffSample, 'rules')
  assert.deepEqual([diffDoc.job.mode, diffDoc.job.units_total], ['rules', 0])
  const diffRulesJob = await waitJob(diffDoc.job.id, ['needs_review'])
  assert.deepEqual([diffRulesJob.result.requirements_created, diffRulesJob.result.duplicates_existing, diffRulesJob.result.needs_review], [4, 0, 0])
  // 批准"质保期"那一条（假模型故意漏抽含"质保期"的句子：它会在第二次运行里消失，而它已经批准）。
  const beforeDiff = (await getJson(`/api/documents/${diffDoc.id}`)).requirements
  assert.deepEqual([...beforeDiff.map(item => item.normalized_text)].sort(), ['变压器应按国家标准完成例行试验，并提供完整的试验报告。', '设备应在交付前完成例行试验（改述标记）。', '短路阻抗：12 %，应符合 GB 1094.1-2013 的要求。', '质保期应不少于 36 个月。'].sort())
  const warranty = beforeDiff.find(item => item.normalized_text === '质保期应不少于 36 个月。')
  const warrantyApproved = await patchRequirement(warranty.id, { compliance_status: 'met', workflow_state: 'approved' })
  assert.equal(warrantyApproved.status, 200, await warrantyApproved.text())
  // 在详情里把模式换成"仅 LLM"再分析一次：新增 1、与已有重复 3、需复核 1（模型标注不确定的那条）。
  detail = await openDetail(rowOf(diffName))
  await detail.getByLabel('抽取模式').selectOption('llm')
  const diffJobCreated = page2.waitForResponse(response => response.url().endsWith('/api/analysis/jobs') && response.request().method() === 'POST')
  await detail.getByRole('button', { name: '开始 AI 分析' }).click()
  const diffJobResponse = await diffJobCreated
  assert.equal(diffJobResponse.status(), 201, await diffJobResponse.text())
  const diffLlmJob = await diffJobResponse.json()
  assert.equal(diffLlmJob.mode, 'llm')
  await detail.locator(`.job-card[data-job-id="${diffLlmJob.id}"]`).getByRole('status', { name: '分析任务状态' }).filter({ hasText: '分析完成，待评审' }).waitFor({ timeout: 60000 })
  const diffLlmDone = await waitJob(diffLlmJob.id, ['needs_review'])
  assert.deepEqual([diffLlmDone.result.requirements_created, diffLlmDone.result.duplicates_existing, diffLlmDone.result.needs_review], [1, 3, 1])
  const diffDocument = await getJson(`/api/documents/${diffDoc.id}`)
  assert.deepEqual([diffDocument.runs.length, diffDocument.runs[0].mode, diffDocument.runs[1].mode], [2, 'llm', 'rules'])
  // LLM 运行通过 4 条、拒收 2 条：伪造的参数单位和伪造的标准号都被校验门拦下。
  assert.deepEqual([diffDocument.runs[0].stats.llm_accepted, diffDocument.runs[0].stats.llm_rejected], [4, 2])
  assert.deepEqual(Object.entries(diffDocument.runs[0].stats.rejected_by_reason).sort(), [['parameter_unit_not_in_source', 1], ['standard_not_in_source', 1]])
  // 接口：差异的汇总与分类。移除的那条关联的需求已批准，所以 approved_missing 为真。
  const analysisDiff = await getJson(`/api/documents/${diffDoc.id}/analysis-diff`)
  assert.deepEqual(analysisDiff.summary, { added: 1, removed: 1, modified: 1, reworded: 1, unchanged: 1 })
  assert.deepEqual(analysisDiff.items.map(item => item.kind), ['added', 'removed', 'modified', 'reworded'])
  assert.deepEqual([analysisDiff.base_run_id, analysisDiff.target_run_id], [diffDocument.runs[1].id, diffDocument.runs[0].id])
  const removedItem = analysisDiff.items.find(item => item.kind === 'removed')
  assert.deepEqual([removedItem.base.requirement_text, removedItem.target, removedItem.approved_missing, removedItem.requirement.workflow_state], ['质保期应不少于 36 个月。', null, true, 'approved'])
  assert.equal(analysisDiff.items.filter(item => item.approved_missing).length, 1)
  assert.equal(analysisDiff.note, '差异只用于对比，不改动任何需求；removed 表示本次运行没有再抽出，是否驳回由人判断。')
  // 运行面板的"判定明细与警告"写出两个拒收原因（等详情自己刷新成最新那次 LLM 运行）。
  await detail.locator('.run-panel .quiet-label').filter({ hasText: /fake-chat/ }).waitFor()
  await detail.locator('.run-details summary').click()
  const rejectionText = await detail.locator('.run-details').innerText()
  assert.match(rejectionText, /拒收原因：.*parameter_unit_not_in_source 1/, `the run panel does not list the fabricated unit: ${rejectionText}`)
  assert.match(rejectionText, /standard_not_in_source 1/, `the run panel does not list the fabricated standard: ${rejectionText}`)
  // 界面：点"对比最近两次分析"，"重跑差异"区域给出汇总和四个分组；已批准而没有再出现的那条有一行醒目的提示。
  const diffLoaded = page2.waitForResponse(response => response.url().includes(`/api/documents/${diffDoc.id}/analysis-diff`) && response.request().method() === 'GET')
  await detail.getByRole('button', { name: '对比最近两次分析' }).click()
  const diffResponse = await diffLoaded
  assert.equal(diffResponse.status(), 200)
  // 请求由界面自己指明要对比的两次运行：最近两次完成的运行（新的在前是本次），不交给接口的默认选择。
  const diffQuery = new URL(diffResponse.url()).searchParams
  assert.deepEqual([diffQuery.get('target_run_id'), diffQuery.get('base_run_id')], [diffDocument.runs[0].id, diffDocument.runs[1].id], 'the dialog must name the two newest completed runs')
  const diffPanel = detail.getByRole('region', { name: '重跑差异' })
  await diffPanel.waitFor()
  assert.ok((await diffPanel.innerText()).includes('新增 1 · 移除 1 · 标签变化 1 · 仅表述变化 1（另有 1 条未变）'), `the diff panel does not summarise the four kinds: ${await diffPanel.innerText()}`)
  assert.deepEqual(await diffPanel.locator('.diff-group').evaluateAll(groups => groups.map(group => group.getAttribute('data-kind'))), ['added', 'removed', 'modified', 'reworded'])
  assert.equal(await diffPanel.locator('.diff-missing').count(), 1)
  assert.match(await diffPanel.locator('.diff-missing').innerText(), /已批准需求在本次运行中未再出现/)
  // 标签变化逐项写"旧 → 新"（风险 low → medium，多出参数和标准号）；仅表述变化并排给出两种表述。
  const modifiedItem = diffPanel.locator('.diff-item[data-kind="modified"]')
  for (const expected of ['风险等级：一般 → 需关注', '参数：0 项 → 1 项', '标准引用：0 项 → 1 项']) {
    assert.ok((await modifiedItem.innerText()).includes(expected), `the modified entry does not list "${expected}": ${await modifiedItem.innerText()}`)
  }
  const rewordedItem = diffPanel.locator('.diff-item[data-kind="reworded"]')
  assert.match(await rewordedItem.innerText(), /设备应在交付前完成例行试验（改述标记）。[\s\S]*设备应在交付前完成例行试验。/, 'the reworded entry must show both wordings side by side')
  await diffPanel.scrollIntoViewIfNeeded()
  await page2.screenshot({ path: path.join(output, 'document-analysis-diff.png') })
  await closeDetail(detail)
  // 运行少于两次的文档："对比最近两次分析"不可点、写明原因，并且不发请求（后端对这种情况回 409，留到下面用接口验证）。
  assert.equal((await getJson(`/api/documents/${multi.id}`)).runs.length, 1, 'this step needs a document with exactly one extraction run')
  let diffRequests = 0
  const countDiffRequests = request => { if (request.url().includes('/analysis-diff')) diffRequests += 1 }
  page2.on('request', countDiffRequests)
  detail = await openDetail(rowOf(multiName))
  assert.equal(await detail.getByRole('button', { name: '对比最近两次分析' }).isDisabled(), true, 'the compare button must be disabled for a document with fewer than two runs')
  assert.ok((await detail.locator('.diff-section').innerText()).includes('至少需要两次完成的抽取运行才能对比'), 'the dialog must say why the comparison is unavailable')
  assert.equal(await detail.getByRole('region', { name: '重跑差异' }).count(), 0)
  await closeDetail(detail)
  page2.off('request', countDiffRequests)
  assert.equal(diffRequests, 0, 'the dialog requested an analysis diff although the button was disabled')
  // 接口层的 409 / 404 / 422 用脚本自己的 fetch 验证。
  const singleRun = await fetch(`${base}/api/documents/${multi.id}/analysis-diff`)
  assert.deepEqual([singleRun.status, (await singleRun.json()).detail], [409, '这份文档只有一次抽取运行，没有可比较的基线'])
  const foreignRun = await fetch(`${base}/api/documents/${multi.id}/analysis-diff?base_run_id=${diffDocument.runs[1].id}`)
  assert.deepEqual([foreignRun.status, (await foreignRun.json()).detail], [404, '抽取运行不存在或不属于这份文档'])
  const sameRun = await fetch(`${base}/api/documents/${diffDoc.id}/analysis-diff?base_run_id=${analysisDiff.target_run_id}&target_run_id=${analysisDiff.target_run_id}`)
  assert.deepEqual([sameRun.status, (await sameRun.json()).detail], [422, '基线运行和目标运行不能是同一个'])
  // 手机宽度下的重跑差异：差异小节在任务面板之外，卡片内部不横向溢出。
  await page2.setViewportSize({ width: 375, height: 812 })
  await rowOf(diffName).locator('.document-name').click()
  detail = page2.getByRole('dialog', { name: '文档解析详情' })
  await detail.locator('.diff-section').waitFor()
  await detail.getByRole('button', { name: '对比最近两次分析' }).click()
  await detail.getByRole('region', { name: '重跑差异' }).waitFor()
  assert.equal(await detail.locator('.document-dialog-card').evaluate(element => element.scrollWidth <= element.clientWidth), true, 'the rerun diff makes the document dialog overflow horizontally on a phone')
  await assertNoPageOverflow(page2, 'Mobile documents with the rerun diff')
  await page2.screenshot({ path: path.join(output, 'document-analysis-diff-mobile.png') })
  await closeDetail(detail)
  await page2.setViewportSize({ width: 1440, height: 1000 })
  // 差异只对最近两次运行有效：同一份文档再分析一次之后，已经显示的差异随之清掉，不停留在更早那两次的对比上。
  // 规则通道重跑：四条规则候选都已存在，所以只是重复、不新增；已批准的那条不受影响。
  detail = await openDetail(rowOf(diffName))
  await detail.getByRole('button', { name: '对比最近两次分析' }).click()
  await detail.getByRole('region', { name: '重跑差异' }).waitFor()
  await detail.getByLabel('抽取模式').selectOption('rules')
  const rerunCreated = page2.waitForResponse(response => response.url().endsWith('/api/analysis/jobs') && response.request().method() === 'POST')
  await detail.getByRole('button', { name: '用规则通道抽取' }).click()
  const rerunResponse = await rerunCreated
  assert.equal(rerunResponse.status(), 201, await rerunResponse.text())
  const rerunJob = await rerunResponse.json()
  assert.equal(rerunJob.mode, 'rules')
  await detail.locator(`.job-card[data-job-id="${rerunJob.id}"]`).getByRole('status', { name: '分析任务状态' }).filter({ hasText: '分析完成，待评审' }).waitFor({ timeout: 60000 })
  const rerunDone = await waitJob(rerunJob.id, ['needs_review'])
  assert.deepEqual([rerunDone.result.requirements_created, rerunDone.result.duplicates_existing], [0, 4])
  const rerunDocument = await getJson(`/api/documents/${diffDoc.id}`)
  assert.deepEqual([rerunDocument.runs.length, rerunDocument.runs[0].mode, rerunDocument.runs[0].id, rerunDocument.runs[0].model], [3, 'rules', rerunDone.result.run_id, null])
  // 详情自己刷新成最新那次运行（规则通道：无模型参与）之后，差异区域必须消失。
  await detail.locator('.run-panel .quiet-label').filter({ hasText: '无模型参与' }).waitFor()
  await detail.getByRole('region', { name: '重跑差异' }).waitFor({ state: 'detached' })
  assert.equal(await detail.getByRole('region', { name: '重跑差异' }).count(), 0, 'the diff of two older runs must not stay on screen once the document has a newer run')
  // 再点一次"对比最近两次分析"，给出的是新的最近两次（LLM 运行 → 规则重跑）：这次已批准的那一句又抽到了，不再提示"未再出现"。
  const newDiffLoaded = page2.waitForResponse(response => response.url().includes(`/api/documents/${diffDoc.id}/analysis-diff`) && response.request().method() === 'GET')
  await detail.getByRole('button', { name: '对比最近两次分析' }).click()
  const newDiffResponse = await newDiffLoaded
  assert.equal(newDiffResponse.status(), 200)
  const newDiffQuery = new URL(newDiffResponse.url()).searchParams
  assert.deepEqual([newDiffQuery.get('target_run_id'), newDiffQuery.get('base_run_id')], [rerunDone.result.run_id, analysisDiff.target_run_id], 'after a rerun the dialog must name the rules rerun and the llm run before it')
  await detail.getByRole('region', { name: '重跑差异' }).waitFor()
  const newDiffText = await detail.getByRole('region', { name: '重跑差异' }).innerText()
  assert.ok(newDiffText.includes('新增 1 · 移除 1 · 标签变化 1 · 仅表述变化 1（另有 1 条未变）'), `the dialog must compare the two newest runs after a rerun: ${newDiffText}`)
  assert.ok(newDiffText.includes(`基线 ${shortIdOf(analysisDiff.target_run_id)} → 本次 ${shortIdOf(rerunDone.result.run_id)}`), `the diff heading must name the two newest runs: ${newDiffText}`)
  assert.equal(await detail.locator('.diff-missing').count(), 0, 'the approved candidate was extracted again by the rerun and must not be reported as missing')
  await closeDetail(detail)
  const newDiff = await getJson(`/api/documents/${diffDoc.id}/analysis-diff`)
  assert.deepEqual([newDiff.base_run_id, newDiff.target_run_id, newDiff.summary], [analysisDiff.target_run_id, rerunDone.result.run_id, { added: 1, removed: 1, modified: 1, reworded: 1, unchanged: 1 }])
  const rerunAdded = newDiff.items.find(item => item.kind === 'added')
  assert.deepEqual([rerunAdded.target.source, rerunAdded.target.requirement_text, rerunAdded.requirement.id, rerunAdded.requirement.workflow_state], ['rules', '质保期应不少于 36 个月。', warranty.id, 'approved'])
  assert.equal(newDiff.items.filter(item => item.approved_missing).length, 0)
  // 规则重跑只是重复、不新增：已批准的那条和它的建议行都没被动过。
  const warrantyNow = await getJson(`/api/requirements/${warranty.id}`)
  assert.deepEqual([warrantyNow.requirement.workflow_state, warrantyNow.requirement.human_edited, warrantyNow.suggestion.decision, warrantyNow.suggestion.run_id], ['approved', false, 'accepted', rerunDone.result.run_id])
  // 模型标注不确定的候选带"需复核"标记：抽屉写出原因、不确定性和参数。
  const uncertain = (await getJson('/api/requirements')).items.find(item => item.normalized_text === '额定容量：240 MVA（不确定标记）。')
  assert.ok(uncertain, 'the LLM run must add the candidate the fake model marked as uncertain')
  assert.deepEqual([uncertain.needs_review, uncertain.review_reason, uncertain.uncertainty_reason, uncertain.parameters.map(parameter => [parameter.name, parameter.value, parameter.unit, parameter.comparator, parameter.tolerance])], [true, '模型标注不确定：原文只有参数值，没有明确的义务表述', '原文只有参数值，没有明确的义务表述', [['额定容量', '240', 'MVA', '=', null]]])
  await page2.getByRole('button', { name: '需求评审', exact: true }).click()
  await page2.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  await page2.getByLabel('筛选需求').fill('不确定标记')
  await page2.getByRole('button', { name: `评审需求 ${shortIdOf(uncertain.id)}`, exact: true }).click()
  const uncertainDrawer = page2.getByRole('dialog', { name: `需求 ${requirementLabel(uncertain.id)} 评审详情`, exact: true })
  await uncertainDrawer.locator('.review-tag').waitFor()
  await uncertainDrawer.locator('.review-flag').filter({ hasText: '模型标注不确定：原文只有参数值，没有明确的义务表述' }).waitFor()
  assert.match(await uncertainDrawer.locator('.metadata-grid').innerText(), /不确定性\s*原文只有参数值，没有明确的义务表述/, 'the drawer must show the uncertainty reason')
  assert.equal((await uncertainDrawer.locator('.param-list').innerText()).trim(), '额定容量：240 MVA（=）', 'the drawer must write the structured parameter as one line with its comparator')
  await page2.screenshot({ path: path.join(output, 'candidate-uncertain.png') })
  await closeDrawer(uncertainDrawer)
  await openDocuments()
  // 参数和标准号都有的候选：抽屉的"参数与标准"里参数一行一个、标准号是小标签，没有"需复核"标记。
  // 样例是脚本自己编的一行文字，走"仅 LLM"。
  const standardName = '浏览器验收-标准号.txt'
  const standardDoc = await uploadThroughUi(page2, standardName, '短路阻抗：12 %，应符合 GB 1094.1-2013 的要求。', 'llm')
  // 先等页面自己看到任务结束：文档列表每 1.5 秒刷新一次，需求列表是跟着这次刷新重新读的；提前离开文档中心，矩阵就还是旧的。
  await rowOf(standardName).locator('[data-job-status="needs_review"]').waitFor({ timeout: 60000 })
  const standardJob = await waitJob(standardDoc.job.id, ['needs_review'])
  assert.deepEqual([standardJob.result.requirements_created, standardJob.result.duplicates_existing, standardJob.result.needs_review], [1, 0, 0])
  const withStandard = (await getJson('/api/requirements')).items.find(item => item.document_id === standardDoc.id)
  assert.ok(withStandard, 'the llm-only run must add the candidate with a standard reference')
  assert.deepEqual([withStandard.source, withStandard.parameters, withStandard.standards, withStandard.uncertainty_reason, withStandard.human_edited], ['llm', [{ name: '短路阻抗', value: '12', unit: '%', comparator: '=', tolerance: null }], [{ code: 'GB 1094.1-2013' }], null, false])
  await page2.getByRole('button', { name: '需求评审', exact: true }).click()
  await page2.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  // 同一句话在差异文档里也有一条规则候选，所以按需求编号打开，不按行。
  await page2.getByLabel('筛选需求').fill('短路阻抗')
  await page2.getByRole('button', { name: `评审需求 ${shortIdOf(withStandard.id)}`, exact: true }).click()
  const standardDrawer = page2.getByRole('dialog', { name: `需求 ${requirementLabel(withStandard.id)} 评审详情`, exact: true })
  await standardDrawer.locator('.standard-chip').waitFor()
  assert.equal((await standardDrawer.locator('.param-list li').innerText()).trim(), '短路阻抗：12 %（=）', 'the drawer must write the parameter as one line')
  assert.deepEqual(await standardDrawer.locator('.standard-chip').allInnerTexts(), ['GB 1094.1-2013'], 'the drawer must show the standard reference as a chip')
  assert.equal(await standardDrawer.getByText('这条候选没有结构化参数或标准引用。').count(), 0)
  assert.equal(await standardDrawer.locator('.review-tag').count(), 0, 'a candidate the model was not uncertain about must not carry the 需复核 tag')
  assert.match(await standardDrawer.locator('.metadata-grid').innerText(), /不确定性\s*—/, 'the uncertainty field must say — when the model gave no reason')
  await page2.screenshot({ path: path.join(output, 'candidate-standards.png') })
  await closeDrawer(standardDrawer)
  await openDocuments()
  console.log('PASS: rerun diff: a rules run adds 4 candidates; after approving one, an llm-only job adds 1, repeats 3 and flags 1 as 需复核; the run panel lists parameter_unit_not_in_source 1 and standard_not_in_source 1')
  console.log('PASS: rerun diff: GET analysis-diff reports added 1 / removed 1 / modified 1 / reworded 1 / unchanged 1 with approved_missing on the removed one; the dialog summarises all four kinds and highlights 已批准需求在本次运行中未再出现')
  console.log('PASS: rerun diff: with fewer than two runs the button is disabled and sends no request; the API answers 409 / 404 / 422 for a single run, a foreign run and the same run twice; the diff fits a phone')
  console.log('PASS: rerun diff: after a rules rerun the diff of the two older runs disappears from the dialog and comparing again uses the two newest runs; the approved candidate is extracted again, is not reported as missing and is left untouched')
  console.log('PASS: rerun diff: the drawer shows 模型标注不确定, the uncertainty reason and the parameter 额定容量：240 MVA（=）')
  console.log('PASS: candidate review: a candidate with a parameter and a standard reference shows 短路阻抗：12 %（=） and the chip GB 1094.1-2013')

  // 第二段收尾：桌面与手机宽度下带任务徽标的文档中心都没有整页横向溢出。
  await assertNoPageOverflow(page2, 'Desktop documents')
  await assertNoFabricatedProgress(page2)
  await page2.screenshot({ path: path.join(output, 'documents-jobs-desktop.png'), fullPage: true })
  await page2.setViewportSize({ width: 375, height: 812 })
  await page2.screenshot({ path: path.join(output, 'documents-jobs-mobile.png'), fullPage: true })
  await assertNoPageOverflow(page2, 'Mobile documents with job badges')
  // 手机宽度下的文档解析详情：行内的"查看解析"按钮在这个宽度被隐藏，入口是文档名；任务面板和任务卡片要完整可用，卡片内部不横向溢出。
  await rowOf(failName).locator('.document-name').click()
  detail = page2.getByRole('dialog', { name: '文档解析详情' })
  await detail.locator('.job-card').waitFor()
  assert.equal(await detail.getByRole('status', { name: '分析任务状态' }).isVisible(), true)
  assert.equal(await detail.getByRole('button', { name: '开始 AI 分析' }).isVisible(), true)
  assert.equal(await detail.locator('.document-dialog-card').evaluate(element => element.scrollWidth <= element.clientWidth), true, 'the document dialog overflows horizontally on a phone')
  await page2.screenshot({ path: path.join(output, 'document-job-mobile.png') })
  await closeDetail(detail)
  assertClean(fakeStage, 'Stage 2 (fake model)')
  console.log('PASS: fake LLM: desktop 1440px and mobile 375px with job badges; no full-page horizontal overflow')

  // 第二段补充（两个工作线程）：CYBERTRON_JOB_WORKERS=2 时，同一份文档上后建的任务可以先于较早的任务结束。
  // 复审指出的正是这种情形：较早的模型任务还在调用模型，后建的规则任务已经结束——界面上不能因此看不见还在跑的那个。
  // 接口每行只带一个任务，进行中的优先；界面要照实显示它，轮询、取消、结束时的提示和刷新都不能断。
  await page2.close()
  await stopChild(third.child)
  await waitPortFree(port, 'verification backend')
  const parallel = await startBackend({ python, cwd: root, port, env: { ...fakeBackendEnv, CYBERTRON_JOB_WORKERS: '2' } })
  children.push(parallel.child)
  logs.push(parallel.state)
  assert.ok(isRunning(parallel.state), `verification backend with two workers exited right after startup. Logs: ${parallel.state.logs}`)
  const page4 = await browser.newPage({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 1 })
  const parallelStage = watchPage(page4)
  await page4.goto(base)
  await page4.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  await page4.getByRole('button', { name: '导入招标文件' }).click()
  await page4.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  const overlapName = '浏览器验收-后建先结束.txt'
  const overlap = await uploadThroughUi(page4, overlapName, [
    '后建先结束验收文档，以下各行都是独立的技术要求。',
    requirementLines(96, '后建先结束验收'),
    // 这一句既没有强制表达、也不含规则通道的触发词（应、必须、满足、提供……），规则通道不会命中；但假模型会把它抽出来：
    // 这样较早的那个任务结束时会有真正新增的候选，行内的候选数才会变（96 → 97）。
    '交装补充说明：随设备配专用吊具一套及安装图纸两份。',
  ].join('\n'), 'hybrid')
  await waitJob(overlap.job.id, ['running'])
  const overlapRow = page4.locator('.document-row').filter({ hasText: overlapName })
  await overlapRow.getByRole('button', { name: '查看解析' }).click()
  const overlapDialog = page4.getByRole('dialog', { name: '文档解析详情' })
  await overlapDialog.locator('.job-panel').waitFor()
  const quickCreated = page4.waitForResponse(response => response.url().endsWith('/api/analysis/jobs') && response.request().method() === 'POST')
  await overlapDialog.getByLabel('抽取模式').selectOption('rules')
  await overlapDialog.getByRole('button', { name: '用规则通道抽取' }).click()
  const quickResponse = await quickCreated
  assert.equal(quickResponse.status(), 201, await quickResponse.text())
  const quick = await quickResponse.json()
  assert.equal(quick.mode, 'rules')
  const quickDone = await waitJob(quick.id, ['needs_review'])
  assert.equal(quickDone.result.requirements_created, 96)
  assert.equal((await readJob(overlap.job.id)).status, 'running', 'the older model job must still be running: this stage relies on two workers')
  // 接口层面：这一行带的那个任务（last_job）是还在进行的模型任务，不是先结束的规则任务；详情里两个都在。
  const overlapList = (await getJson('/api/documents')).items.find(item => item.id === overlap.id)
  assert.deepEqual([overlapList.last_job.id, overlapList.last_job.status, overlapList.requirement_count], [overlap.job.id, 'running', 96])
  assert.deepEqual((await getJson(`/api/documents/${overlap.id}`)).jobs.map(item => [item.id === quick.id ? 'rules' : 'model', item.status]), [['model', 'running'], ['rules', 'needs_review']])
  // 详情：两张卡片，模型任务还在进行、可以取消；先结束的规则任务也还在（最近结束的那一个）。等详情自己把规则任务刷新到终态。
  const modelCard = overlapDialog.locator(`.job-card[data-job-id="${overlap.job.id}"]`)
  const quickCard = overlapDialog.locator(`.job-card[data-job-id="${quick.id}"]`)
  await quickCard.getByRole('status', { name: '分析任务状态' }).filter({ hasText: '分析完成，待评审' }).waitFor({ timeout: 15000 })
  assert.equal(await overlapDialog.locator('.job-card').count(), 2)
  assert.equal(await quickCard.getByRole('status', { name: '分析任务状态' }).innerText(), '分析完成，待评审')
  // 规则任务在另一条线程上几毫秒就结束了，这时模型任务可能还卡在第一个单元上：已处理 0 个也是真实的计数。
  assert.match(await modelCard.getByRole('status', { name: '分析任务状态' }).innerText(), /^(进行中|校验并写入) · 已处理 \d+ \/ \d+ 单元$/)
  await modelCard.getByRole('button', { name: '取消分析', enabled: true }).waitFor({ timeout: 15000 })
  assert.equal(await modelCard.getByRole('button', { name: '取消分析' }).isEnabled(), true)
  await page4.screenshot({ path: path.join(output, 'document-job-overlap.png') })
  await page4.keyboard.press('Escape')
  await overlapDialog.waitFor({ state: 'hidden' })
  // 列表行：徽标是还在进行的那个模型任务，不是先结束的规则任务；有"取消分析"，它的计数靠轮询继续前进。
  const modelBadge = overlapRow.locator('[data-job-status="running"], [data-job-status="validating"]')
  await modelBadge.waitFor()
  assert.equal(await overlapRow.locator('[data-job-status]').count(), 1)
  assert.equal(await overlapRow.locator('.row-actions').getByRole('button', { name: `取消分析 ${overlapName}`, exact: true }).count(), 1)
  await assertNoPageOverflow(page4, 'Desktop documents with a job running behind a finished one')
  await page4.screenshot({ path: path.join(output, 'documents-job-overlap.png'), fullPage: true })
  const firstCount = Number(/(\d+)\/(\d+) 单元$/.exec(await modelBadge.innerText())[1])
  await modelBadge.filter({ hasText: new RegExp(` ${firstCount + 1}/`) }).waitFor({ timeout: 20000 })
  // 它结束时：提示照常出现，列表照常刷新（行内的候选数 96 → 97），徽标变成"分析完成，待评审"。
  const finishedNotice = `「${overlapName}」分析完成，候选已进入待评审`
  await page4.getByText(finishedNotice).waitFor({ state: 'hidden', timeout: 15000 })
  const modelDone = await waitJob(overlap.job.id, ['needs_review'])
  assert.deepEqual([modelDone.result.requirements_created, modelDone.result.duplicates_existing, modelDone.result.needs_review], [1, 96, 0])
  await page4.getByText(finishedNotice).waitFor({ timeout: 15000 })
  await modelBadge.waitFor({ state: 'detached' })
  await overlapRow.locator('[data-job-status="needs_review"]').waitFor()
  assert.equal(await overlapRow.locator('[data-job-status]').count(), 1)
  await overlapRow.locator('.document-stat').nth(1).getByText('97', { exact: true }).waitFor({ timeout: 15000 })
  console.log('PASS: two workers: when a newer job finishes first, the older running job keeps its row badge, cancel button, polling, finish notice and list refresh')

  // 页面重新打开（新的页面会话，什么都没记住）时情形相同：行里显示的是还在进行的那个任务，不是先结束的规则任务，并且能取消它。
  const hiddenName = '浏览器验收-重新打开.txt'
  const hiddenDoc = await uploadThroughUi(page4, hiddenName, ['重新打开验收文档，以下各行都是独立的技术要求。', requirementLines(96, '重新打开验收')].join('\n'), 'hybrid')
  await waitJob(hiddenDoc.job.id, ['running'])
  const shadowingResponse = await fetch(`${base}/api/analysis/jobs`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ document_id: hiddenDoc.id, mode: 'rules' }) })
  assert.equal(shadowingResponse.status, 201)
  const shadowing = await shadowingResponse.json()
  await waitJob(shadowing.id, ['needs_review'])
  assert.equal((await readJob(hiddenDoc.job.id)).status, 'running')
  const reopened = await browser.newPage({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 1 })
  const reopenedStage = watchPage(reopened)
  await reopened.goto(base)
  await reopened.getByRole('button', { name: '导入招标文件' }).click()
  await reopened.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  const reopenedRow = reopened.locator('.document-row').filter({ hasText: hiddenName })
  const reopenedBadge = reopenedRow.locator('[data-job-status="running"], [data-job-status="validating"]')
  await reopenedBadge.waitFor({ timeout: 30000 })
  assert.equal(await reopenedRow.locator('[data-job-status]').count(), 1)
  const reopenedCancel = reopened.waitForResponse(response => response.url().endsWith(`/api/analysis/jobs/${hiddenDoc.job.id}/cancel`) && response.request().method() === 'POST')
  await reopenedRow.locator('.row-actions').getByRole('button', { name: `取消分析 ${hiddenName}`, exact: true }).click()
  assert.equal((await reopenedCancel).status(), 200)
  await reopenedBadge.filter({ hasText: /^正在取消/ }).waitFor({ timeout: 10000 })
  await reopenedBadge.waitFor({ state: 'detached', timeout: 60000 })
  await reopened.getByText(`「${hiddenName}」的分析任务已取消`).waitFor()
  assert.equal((await readJob(hiddenDoc.job.id)).status, 'cancelled')
  assert.equal(await reopenedRow.locator('[data-job-status]').count(), 1)
  await assertNoFabricatedProgress(page4)
  await assertNoFabricatedProgress(reopened)
  assertClean(parallelStage, 'Stage 2b (two workers)')
  assertClean(reopenedStage, 'Stage 2b (reopened page)')
  await reopened.close()
  await page4.close()
  console.log('PASS: two workers: a freshly opened page shows the job that is still running (not the newer finished one) and cancels it from the row (正在取消 → gone)')

  // 第三段（模型配置写错）：后端读到一个写错的模型配置。这不算"未配置"：界面要说出真正的原因，规则通道照常可用，需要模型的分析不建任务。
  // 沿用第一段的数据库（里面已经有文档）。模型地址指向本机一个弃用端口：后端读到写错的超时就拒绝构造模型，全程不会向它发请求。
  await stopChild(parallel.child)
  await waitPortFree(port, 'verification backend')
  const brokenBackendEnv = {
    ...backendEnv(databases.offline), CYBERTRON_LLM_BASE_URL: 'http://127.0.0.1:9/v1', CYBERTRON_LLM_MODEL: 'fake-chat', CYBERTRON_LLM_TIMEOUT: 'abc',
  }
  const fifth = await startBackend({ python, cwd: root, port, env: brokenBackendEnv })
  children.push(fifth.child)
  logs.push(fifth.state)
  assert.ok(isRunning(fifth.state), `verification backend with a misconfigured model exited right after startup. Logs: ${fifth.state.logs}`)
  const brokenLlm = await getJson('/api/settings/llm')
  assert.deepEqual([brokenLlm.configured, brokenLlm.model, brokenLlm.error === undefined], [false, null, false], `a wrong configuration must be reported as an error, not as "not configured": ${JSON.stringify(brokenLlm)}`)
  assert.match(brokenLlm.error, /CYBERTRON_LLM_TIMEOUT/)
  const page3 = await browser.newPage({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 1 })
  const brokenStage = watchPage(page3)
  await page3.goto(base)
  await page3.getByRole('heading', { name: '让每一条承诺，都能回到原文。' }).waitFor()
  await page3.getByRole('button', { name: '导入招标文件' }).click()
  await page3.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  assert.equal(await page3.getByLabel('上传抽取模式').count(), 0, 'the upload area offered extraction modes although the model configuration is invalid')
  await page3.getByText('模型配置有误：上传后只做规则抽取').waitFor()
  // 规则通道不读模型配置：上传、入库和规则任务照常完成。
  const stillRules = await uploadThroughUi(page3, '浏览器验收-配置写错.txt', `配置写错验收 ${Date.now()}\n设备应支持远程告警。`)
  assert.deepEqual([stillRules.job.mode, stillRules.job.status], ['rules', 'queued'])
  assert.equal((await waitJob(stillRules.job.id, ['needs_review'])).result.requirements_created, 1)
  await page3.locator('.document-row').filter({ hasText: '浏览器验收-配置写错.txt' }).locator('[data-job-status="needs_review"]').waitFor({ timeout: 30000 })
  // "开始 AI 分析"不建任务，而是带人去看原因；"模块与接入"写的是"配置有误"和真正的原因，不说"未配置"。
  const firstDocument = (await getJson('/api/documents')).items[0]
  await page3.locator('.document-row').first().getByRole('button', { name: '查看解析' }).click()
  const brokenDialog = page3.getByRole('dialog', { name: '文档解析详情' })
  await brokenDialog.locator('.job-panel').waitFor()
  assert.equal(await brokenDialog.getByLabel('抽取模式').count(), 0, 'the document dialog offered extraction modes although the model configuration is invalid')
  assert.equal(await brokenDialog.getByRole('button', { name: '开始 AI 分析' }).isEnabled(), true)
  const jobsBefore = (await getJson(`/api/documents/${firstDocument.id}`)).jobs.length
  await brokenDialog.getByRole('button', { name: '开始 AI 分析' }).click()
  await brokenDialog.waitFor({ state: 'hidden' })
  await page3.getByRole('heading', { name: '模块与接入', exact: true }).waitFor()
  await page3.getByText('模型配置有误：请按"模块与接入"里显示的原因修正 .env 并重启后再开始 AI 分析').waitFor()
  assert.equal((await getJson(`/api/documents/${firstDocument.id}`)).jobs.length, jobsBefore, '开始 AI 分析 must not create a job while the model configuration is invalid')
  const llmCard = page3.locator('.embedding-console').first()
  assert.equal(await llmCard.locator('h2').innerText(), '模型配置有误')
  assert.match(await llmCard.locator('.provider-state').innerText(), /配置有误/)
  assert.match(await llmCard.innerText(), /CYBERTRON_LLM_TIMEOUT/)
  assert.doesNotMatch(await llmCard.innerText(), /未配置/, 'the LLM card says 未配置 although the configuration is wrong, not missing')
  await page3.screenshot({ path: path.join(output, 'modules-misconfigured-llm.png'), fullPage: true })
  // 回到文档中心：规则通道的入口照常可用，照旧没有任何百分比或进度条。
  await page3.getByRole('button', { name: '文档中心', exact: true }).click()
  await page3.getByRole('heading', { name: '文档中心', exact: true }).waitFor()
  await page3.locator('.document-row').first().getByRole('button', { name: '查看解析' }).click()
  await page3.getByRole('dialog', { name: '文档解析详情' }).locator('.job-panel').waitFor()
  assert.equal(await page3.getByRole('dialog', { name: '文档解析详情' }).getByRole('button', { name: '用规则通道抽取' }).isEnabled(), true)
  await assertNoFabricatedProgress(page3)
  await page3.screenshot({ path: path.join(output, 'document-job-misconfigured.png') })
  // 模型配置写错时，这一阶段新增的两个需要模型的入口（抽屉里的"生成符合性建议"、检索页的"LLM 重排"）同样不发那个注定被拒绝的请求：
  // 提示说的是"配置有误"而不是"未配置"，并带人去"模块与接入"（那里写着真正的原因）。
  await page3.keyboard.press('Escape')
  await page3.getByRole('dialog', { name: '文档解析详情' }).waitFor({ state: 'hidden' })
  await page3.getByRole('button', { name: '需求评审', exact: true }).click()
  await page3.getByRole('heading', { name: '需求评审矩阵' }).waitFor()
  await page3.getByRole('button', { name: /^评审需求 / }).first().click()
  const brokenDrawer = page3.getByRole('dialog', { name: /^需求 REQ-/ })
  const brokenPanel = brokenDrawer.getByRole('region', { name: '符合性建议', exact: true })
  await brokenPanel.getByText('模型配置有误：请先按“模块与接入”里的原因修正 .env 并重启，再生成符合性建议。', { exact: true }).waitFor()
  let brokenComplianceRequests = 0
  const countBrokenCompliance = request => { if (request.url().includes('/compliance-suggestions')) brokenComplianceRequests += 1 }
  page3.on('request', countBrokenCompliance)
  await brokenPanel.getByRole('button', { name: '生成符合性建议', exact: true }).click()
  await brokenDrawer.waitFor({ state: 'hidden' })
  page3.off('request', countBrokenCompliance)
  assert.equal(brokenComplianceRequests, 0, '生成符合性建议 must not send any request while the model configuration is invalid')
  await page3.getByRole('heading', { name: '模块与接入', exact: true }).waitFor()
  await page3.getByText('模型配置有误：请按模块与接入里显示的原因修正 .env 并重启后再生成符合性建议', { exact: true }).waitFor()
  await page3.locator('.toast').getByRole('button', { name: '关闭提示' }).click()
  await page3.getByRole('button', { name: '混合检索', exact: true }).click()
  await page3.getByRole('textbox', { name: '检索需求' }).fill('套管爬电比距')
  await Promise.all([
    page3.waitForResponse(response => response.url().endsWith('/api/search') && response.request().method() === 'POST'),
    page3.getByRole('button', { name: '检索', exact: true }).click(),
  ])
  await page3.locator('.search-result').first().waitFor()
  let brokenSearchRequests = 0
  const countBrokenSearch = request => { if (request.url().endsWith('/api/search') && request.method() === 'POST') brokenSearchRequests += 1 }
  page3.on('request', countBrokenSearch)
  await page3.getByRole('button', { name: 'LLM 重排', exact: true }).click()
  await page3.getByRole('heading', { name: '模块与接入', exact: true }).waitFor()
  page3.off('request', countBrokenSearch)
  assert.equal(brokenSearchRequests, 0, 'LLM 重排 must not send any /api/search request while the model configuration is invalid')
  await page3.getByText('模型配置有误：请按模块与接入里显示的原因修正 .env 并重启后再使用 LLM 重排', { exact: true }).waitFor()
  await page3.locator('.toast').getByRole('button', { name: '关闭提示' }).click()
  await assertNoFabricatedProgress(page3)
  assertClean(brokenStage, 'Stage 3 (misconfigured model)')
  console.log('PASS: misconfigured model: upload still runs the rule channel; 开始 AI 分析 creates no job and leads to the real reason; the LLM card says 配置有误, not 未配置')
  console.log('PASS: misconfigured model: 生成符合性建议 and LLM 重排 send no request either, say 配置有误 with the way to the real reason, and lead to 模块与接入')
  console.log('PASS: zero console errors, zero page errors, zero HTTP >= 400 on the main pages of every stage')
  console.log(`Screenshots: ${output}`)
} catch (error) {
  console.error(error)
  for (const state of logs) console.error(state.logs)
  process.exitCode = 1
} finally {
  if (browser) await browser.close()
  for (const child of children) await stopChild(child)
}
