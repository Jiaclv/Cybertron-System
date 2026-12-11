import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import type { AnalysisJob, ComplianceSuggestion, Requirement, RequirementDetail, RetrievalCandidate, RetrievalSnapshot } from '../../types'
import { CompliancePanel, SuggestionAcceptForm, SuggestionRejectForm } from '../CompliancePanel'
import type { AcceptForm } from '../../lib/compliance'

const FORGED = 'evidence:00000000-0000-0000-0000-000000000000'

function requirement(): Requirement {
  return {
    id: 'r1', document_id: 'd1', document_name: '规范书.txt', source_locator: '第 1 页 · 块 3',
    original_text: '变压器应满足技术要求。', normalized_text: '变压器应满足技术要求。', category: '性能参数', discipline: '电磁与损耗',
    mandatory: true, risk: 'low', compliance_status: 'unknown', workflow_state: 'pending', owner: '', review_note: '', revision: 1,
    extraction_method: 'x', page: 1, block_ids: ['b3'], source: 'llm', needs_review: false, review_reason: null,
    modality: '应', risk_type: '性能与成本', risk_reason: '', confidence: null, model: 'm', prompt_version: 'extract-v2',
    parameters: [], standards: [], uncertainty_reason: null, human_edited: false,
  }
}

function candidate(overrides: Partial<RetrievalCandidate> = {}): RetrievalCandidate {
  return {
    ref: 'evidence:11111111-1111-1111-1111-111111111111', kind: 'product_data', title: 'S13-240 产品数据表', source_ref: '产品数据表 S13-240 · 第 3 页',
    scope: { 型号: 'S13-240' }, valid_from: '2026-01-01', valid_until: null, version: '1', applicable: true, inapplicable_reason: null,
    keyword_rank: 1, vector_rank: 2, fused_rank: 1, rerank_rank: null, reason: null, cited: true, ...overrides,
  }
}

const APPLICABLE = candidate()
const NO_SCOPE = candidate({ ref: 'evidence:22222222-2222-2222-2222-222222222222', kind: 'price', title: '报价单', source_ref: '报价单 2026 · 第 1 页', scope: {}, valid_from: null, keyword_rank: 2, vector_rank: 1, fused_rank: 2, cited: false, applicable: false, inapplicable_reason: '缺少适用范围或日期，不能作为依据' })
const EXPIRED = candidate({ ref: 'evidence:33333333-3333-3333-3333-333333333333', kind: 'performance', title: '温升试验报告', source_ref: '试验报告 · 第 5 页', valid_until: '2020-12-31', keyword_rank: null, vector_rank: 3, fused_rank: 3, cited: false, applicable: false, inapplicable_reason: '证据已于 2020-12-31 失效' })

function snapshot(overrides: Partial<RetrievalSnapshot> = {}): RetrievalSnapshot {
  return {
    query: '变压器应满足技术要求', requirement_revision: 1, retrieved_at: '2026-12-11T02:00:00Z', limit: 8,
    embedding: { provider: 'local', model: 'local-hash-v1', dimension: 256 }, keyword_rank: {}, vector_rank: {}, fused_rank: [],
    rerank_status: 'skipped', rerank_error: null, vector_warning: null, candidates: [APPLICABLE], ...overrides,
  }
}

function suggestion(overrides: Partial<ComplianceSuggestion> = {}): ComplianceSuggestion {
  return {
    id: 's1', requirement_id: 'r1', job_id: 'j1', status: 'partial', validation_status: 'accepted', validation_errors: [],
    evidence_links: [{ ...APPLICABLE, text: '产品的技术数据与试验结果。' }], assumptions: ['假设产品资料适用于本项目'], deviation: '偏差说明',
    clarifications: ['请澄清适用型号'], reason_summary: '理由摘要', retrieval_snapshot: snapshot(), rerank_status: 'skipped', rerank_error: null,
    model: 'fake-chat', prompt_version: 'compliance-v1', reasoning_effort: 'max', decision: 'pending', decision_note: '', decided_at: null,
    invalidated_at: null, invalid_reason: null, unusable_evidence: [], created_at: '2026-12-11T02:03:00Z', ...overrides,
  }
}

function job(overrides: Partial<AnalysisJob> = {}): AnalysisJob {
  return {
    id: 'j1', job_type: 'compliance', document_id: null, requirement_id: 'r1', mode: 'llm', status: 'running', stage: 'retrieving', attempt: 1, cancel_requested: false,
    error_code: null, error: null, units_done: 0, units_total: 2, llm_calls: 0, prompt_tokens: 0, completion_tokens: 0, elapsed_ms: 1200,
    provider: 'fake', model: 'fake-chat', prompt_version: 'compliance-v1', reasoning_effort: null, input_hash: 'a'.repeat(64), retry_of_job_id: null, run_id: null,
    result: null, created_at: '2026-12-11T02:02:00Z', started_at: '2026-12-11T02:02:01Z', finished_at: null, ...overrides,
  }
}

function detail(suggestions: ComplianceSuggestion[], complianceJob: AnalysisJob | null = null): RequirementDetail {
  return { requirement: requirement(), audits: [], blocks: [], suggestion: null, compliance_suggestions: suggestions, compliance_job: complianceJob }
}

/**
 * 只走渲染这一步，不跑副作用（任务轮询、读详情都在 effect 里）。详情在挂载时就有，所以卡片直接按它渲染。
 * 测试环境里 vite 的开发插件会给每个 JSX 元素写上 code-path="文件:行:列"（只在 vite serve 下生效，构建产物里没有）：断言标记之前先去掉它。
 * 图标（路径数据很长，与断言无关）折叠成一个空的 <svg/>：按钮的属性和文字照样可以逐字核对。
 */
const plain = (html: string) => html.replace(/ code-path="[^"]*"/g, '').replace(/<svg[\s\S]*?<\/svg>/g, '<svg/>')
/** detailLoadError：抽屉第一次读详情就失败时的原因文字（此时详情是 null）。 */
const render = (options: { suggestions?: ComplianceSuggestion[]; job?: AnalysisJob | null; configured?: boolean; llmError?: string; detailMissing?: boolean; detailLoadError?: string } = {}) => plain(renderToStaticMarkup(<CompliancePanel
  item={requirement()}
  detail={options.detailMissing ? null : detail(options.suggestions ?? [], options.job ?? null)}
  detailLoadError={options.detailLoadError ?? ''}
  onRetryDetail={() => undefined}
  llmConfigured={options.configured ?? true}
  llmError={options.llmError ?? ''}
  onSaved={async () => undefined}
  onExplain={() => undefined}
/>))

// 带图标的按钮：图标之后的文字认出它，不会把"确认接受建议"当成"接受建议"。
const button = (text: string) => `<svg/> ${text}</button>`
const rows = (html: string) => html.split('<li class="evidence-candidate').slice(1)

describe('CompliancePanel 的标题、空状态与生成入口', () => {
  it('is a region named 符合性建议 with the agreed title, subtitle, the generate button, the rerank checkbox and the empty state', () => {
    const html = render()
    expect(html).toContain('<section class="compliance-panel" aria-label="符合性建议">')
    expect(html).toContain('<span>符合性建议</span>')
    expect(html).toContain('<p class="compliance-subtitle">证据来自已批准的历史需求和证据条目；建议只是建议，人工接受后才改变正式符合性。</p>')
    expect(html).toContain(button('生成符合性建议'))
    expect(html).toContain('<input type="checkbox"'); expect(html).toContain('启用 LLM 重排')
    expect(html).not.toContain('checked=""')
    expect(html).toContain('还没有生成过符合性建议。')
    expect(html).not.toContain('compliance-card')
  })

  it('never shows a percentage: the panel has no progress bar and no fabricated progress', () => {
    for (const html of [render(), render({ suggestions: [suggestion()], job: job() }), render({ suggestions: [suggestion({ retrieval_snapshot: snapshot({ candidates: [APPLICABLE, NO_SCOPE, EXPIRED] }) })] })]) {
      expect(html).not.toMatch(/\d\s*[%％]/)
      expect(html).not.toContain('progressbar')
      expect(html).not.toContain('<progress')
    }
  })

  // 未配置模型时按钮照样可点（点击由抽屉带人去配置说明），面板不假装在处理。
  it('keeps the generate button clickable without a model and says where a click leads', () => {
    const html = render({ configured: false })
    expect(html).toContain(`<button class="button button-primary">${button('生成符合性建议')}`)
    expect(html).toContain('模型未配置：点“生成符合性建议”会带你去配置说明。')
  })

  it('talks about a wrong configuration, not a missing one, when the backend reported an error', () => {
    const html = render({ configured: false, llmError: 'CYBERTRON_LLM_TIMEOUT 必须是数字' })
    expect(html).toContain('模型配置有误：请先按“模块与接入”里的原因修正 .env 并重启，再生成符合性建议。')
    expect(html).not.toContain('模型未配置')
  })

  it('adds no hint while the model is configured, and reads as loading while the detail has not come back', () => {
    const html = render({ configured: true })
    expect(html).not.toContain('form-hint')
    expect(render({ detailMissing: true })).toContain('正在读取符合性建议…')
  })

  // 复审第 5 条：详情读取失败以前只是把详情设成 null，面板于是一直写着"正在读取"，没有原因也没有重试。
  it('says why the detail could not be read and offers a retry instead of reading as loading for ever', () => {
    const html = render({ detailMissing: true, detailLoadError: '请求失败（500）' })
    expect(html).toContain('<div class="inline-error" role="alert"><svg/><span>读取需求详情失败：请求失败（500）。符合性建议暂时无法显示。</span></div>')
    expect(html).toContain('<button class="button button-secondary"><svg/> 重试</button>')
    expect(html).not.toContain('正在读取符合性建议…')
    // 不知道这条需求有没有建议：不能写成"还没有生成过"。
    expect(html).not.toContain('还没有生成过符合性建议。')
    expect(html).not.toContain('compliance-card')
  })
})

describe('CompliancePanel 的建议卡片', () => {
  it('shows the status badge with 模型建议, the decision and the four blocks of a pending suggestion', () => {
    const html = render({ suggestions: [suggestion()] })
    expect(html).toContain('<span class="status-badge status-partial">部分符合</span><span class="compliance-card-kind">模型建议</span>')
    expect(html).toContain('决定：待处理')
    expect(html).toContain('<dt>判断理由</dt><dd>理由摘要</dd>')
    expect(html).toContain('<dt>偏差</dt><dd>偏差说明</dd>')
    expect(html).toContain('<dt>假设</dt><dd><span class="compliance-list-item">假设产品资料适用于本项目</span></dd>')
    expect(html).toContain('<dt>澄清问题</dt><dd><span class="compliance-list-item">请澄清适用型号</span></dd>')
    expect(html).toContain('fake-chat')
  })

  it('offers 接受建议 and 驳回建议 on a pending suggestion that passed the gate', () => {
    const html = render({ suggestions: [suggestion()] })
    expect(html).toContain(button('接受建议'))
    expect(html).toContain(button('驳回建议'))
    expect(html).not.toContain(button('确认证据不足'))
    expect(html).not.toContain('建议被校验门拒收')
  })

  // 门 C 拒收的建议照样落库（status 还是模型的原样值）：界面先看 validation_status，不提供接受。
  it('heads a rejected suggestion with 建议被校验门拒收 and its reasons, offers no way to accept it, but lets it be rejected', () => {
    const html = render({ suggestions: [suggestion({ status: 'met', validation_status: 'rejected', validation_errors: [`evidence_ref_unknown: ${FORGED}`, 'status_without_evidence: met'] })] })
    expect(html).toContain('建议被校验门拒收')
    expect(html).toContain(`<li>引用了候选之外的证据 ID：${FORGED}</li>`)
    expect(html).toContain('<li>没有证据引用却给出符合性结论：met</li>')
    expect(html).not.toContain('模型建议')
    expect(html).not.toContain('status-badge status-met') // 被拒收的"符合"不能显示成一个可采信的状态徽标
    expect(html).not.toContain(button('接受建议'))
    expect(html).not.toContain(button('确认接受建议'))
    expect(html).toContain(button('驳回建议'))
  })

  it('offers only 确认证据不足 on a suggestion generated without any usable evidence', () => {
    const html = render({ suggestions: [suggestion({ status: 'unknown', validation_status: 'unknown_no_evidence', model: null, prompt_version: null, reason_summary: '未检索到可用的证据', evidence_links: [], assumptions: [], deviation: '', clarifications: [], retrieval_snapshot: snapshot({ candidates: [] }) })] })
    expect(html).toContain('<span class="status-badge status-unknown">待判断</span>')
    expect(html).toContain('未检索到可用的证据')
    expect(html).toContain('未调用模型')
    expect(html).toContain(button('确认证据不足'))
    expect(html).not.toContain(button('接受建议'))
    expect(html).not.toContain(button('驳回建议'))
    // 没有检索到任何证据时证据这一块照样渲染（复审第 7 条）：条数如实写 0，不因为"没有候选"就整块不显示。
    expect(html).toContain('<span>检索到的证据（0 条，0 条可用）</span>')
    expect(html).toContain('<p class="compliance-note">这次检索没有召回任何证据。</p>')
    expect(html).toContain('<ul class="evidence-candidates"></ul>')
    expect(html).not.toContain('<li class="evidence-candidate')
    // 空的正文块写 —，不留空白。
    expect(html).toContain('<dt>偏差</dt><dd>—</dd>')
    expect(html).toContain('<dt>假设</dt><dd>—</dd>')
  })

  it('offers nothing once the suggestion was decided, and writes how it was decided', () => {
    const accepted = render({ suggestions: [suggestion({ decision: 'accepted', decision_note: '已核对', decided_at: '2026-12-11T02:10:00Z' })] })
    expect(accepted).toContain('决定：已接受 · 备注：已核对')
    expect(accepted).not.toContain(button('接受建议'))
    expect(accepted).not.toContain(button('驳回建议'))
    const rejected = render({ suggestions: [suggestion({ decision: 'rejected', decision_note: '证据范围不符', decided_at: '2026-12-11T02:10:00Z' })] })
    expect(rejected).toContain('决定：已驳回 · 原因：证据范围不符')
    expect(rejected).not.toContain(button('接受建议'))
    expect(rejected).not.toContain(button('驳回建议'))
    const superseded = render({ suggestions: [suggestion({ decision: 'superseded' })] })
    expect(superseded).toContain('决定：已取代')
    expect(superseded).not.toContain(button('接受建议'))
  })

  // 复审第 1、6 条：证据过了失效日期、需求的类别被改成日期敏感的，这不会让建议失效，但照模型给的结论接受会被后端拒绝（409）。
  it('warns on a pending suggestion whose cited evidence can no longer be used, and still lets it be handled', () => {
    const html = render({ suggestions: [suggestion({ unusable_evidence: [{ ref: APPLICABLE.ref, reason: '证据已失效（有效期至 2026-12-01），不能作为依据' }] })] })
    expect(html).toContain('<p class="compliance-warning"><svg/> 所引用的证据里有 1 条此刻已不能作为依据（证据列表里已标出）：照模型给的结论接受会被拒绝。可以把建议状态改成“待判断”后确认，或者重新生成建议。</p>')
    expect(html).toContain('<span class="unusable-tag">现已不能作为依据</span>')
    // 建议没有失效：仍然可以打开接受表单（里面只有确认为待判断可以提交）或者驳回。
    expect(html).toContain(button('接受建议'))
    expect(html).toContain(button('驳回建议'))
  })

  it('asks for the compliance to be judged again under an accepted suggestion whose evidence can no longer be used', () => {
    const html = render({ suggestions: [suggestion({ decision: 'accepted', unusable_evidence: [{ ref: APPLICABLE.ref, reason: '证据已失效（有效期至 2026-12-01），不能作为依据' }] })] })
    expect(html).toContain('<p class="compliance-warning"><svg/> 这条结论引用的证据里有 1 条此刻已不能作为依据（证据列表里已标出），请重新判断符合性。</p>')
    expect(html).not.toContain(button('接受建议'))
  })

  it('adds no warning while the cited evidence can still be used, and none on top of the line of an invalidated suggestion', () => {
    expect(render({ suggestions: [suggestion()] })).not.toContain('compliance-warning')
    const invalidated = render({ suggestions: [suggestion({ decision: 'accepted', invalidated_at: '2026-12-11T03:00:00Z', invalid_reason: '证据条目已撤销：报价更新', unusable_evidence: [{ ref: APPLICABLE.ref, reason: '证据已撤销，不能作为依据' }] })] })
    expect(invalidated).toContain('所依赖的证据已失效：证据条目已撤销：报价更新')
    expect(invalidated).not.toContain('compliance-warning')
    // 失效的那一行说"证据已失效"，列表里要能看出是哪一条。
    expect(invalidated).toContain('<span class="unusable-tag">现已不能作为依据</span>')
    expect(invalidated).toContain('<span>检索到的证据（1 条，生成时 1 条可用，其中 1 条现已不能作为依据）</span>')
  })

  // 证据失效只打标记：已接受的建议仍是已接受，但不能再被接受，写出失效。
  it('marks a suggestion whose evidence was invalidated: it cannot be accepted any more', () => {
    const html = render({ suggestions: [suggestion({ decision: 'accepted', invalidated_at: '2026-12-11T03:00:00Z', invalid_reason: '证据条目已撤销：报价更新' })] })
    expect(html).toContain('决定：已接受')
    expect(html).toContain('所依赖的证据已失效：证据条目已撤销：报价更新')
    expect(html).not.toContain(button('接受建议'))
    expect(html).not.toContain(button('驳回建议'))
    // 还待处理、但证据已失效：接受会被拒绝（409），只能驳回。
    const pending = render({ suggestions: [suggestion({ invalidated_at: '2026-12-11T03:00:00Z' })] })
    expect(pending).not.toContain(button('接受建议'))
    expect(pending).toContain(button('驳回建议'))
  })

  it('lists the newest five suggestions and offers to show the rest', () => {
    const many = Array.from({ length: 7 }, (_, index) => suggestion({ id: `s${index}` }))
    const html = render({ suggestions: many })
    expect(html.match(/<article class="compliance-card/g)).toHaveLength(5)
    expect(html).toContain('显示全部 7 条')
    expect(html).not.toContain('data-suggestion-id="s5"')
  })
})

describe('CompliancePanel 的证据列表', () => {
  const withEvidence = (overrides: Partial<RetrievalSnapshot> = {}) => render({ suggestions: [suggestion({ retrieval_snapshot: snapshot({ candidates: [APPLICABLE, NO_SCOPE, EXPIRED], ...overrides }) })] })

  it('counts every retrieved candidate and the usable ones, including the ones the model did not cite', () => {
    const html = withEvidence()
    expect(html).toContain('<span>检索到的证据（3 条，1 条可用）</span>')
    expect(rows(html)).toHaveLength(3)
  })

  it('gives every candidate its type, title, source, scope, both dates and the applicability the backend computed', () => {
    const [cited, noScope, expired] = rows(withEvidence())
    expect(cited).toContain('<span class="evidence-kind">产品资料</span><strong>S13-240 产品数据表</strong><span class="cited-tag">已引用</span>')
    expect(cited).toContain('<dt>来源</dt><dd>产品数据表 S13-240 · 第 3 页</dd>')
    expect(cited).toContain('<dt>适用范围</dt><dd>型号：S13-240</dd>')
    expect(cited).toContain('<dt>生效日期</dt><dd>2026-01-01</dd>')
    expect(cited).toContain('<dt>失效日期</dt><dd>—</dd>')
    // 版本随候选一起落进快照（证据条目的版本、历史需求的"修订 N"），每一条都显示。
    expect(cited).toContain('<dt>版本</dt><dd>1</dd>')
    expect(cited).toContain('<dt>适用性</dt><dd>可用</dd>')
    // 不适用的两条没有被引用，照样把范围、日期和原因摆出来。
    expect(noScope).toContain('<span class="evidence-kind">价格</span>')
    expect(noScope).toContain('<dt>适用范围</dt><dd>—</dd>')
    expect(noScope).toContain('<dt>生效日期</dt><dd>—</dd>')
    expect(noScope).toContain('<dt>适用性</dt><dd>不适用：缺少适用范围或日期，不能作为依据</dd>')
    expect(noScope).not.toContain('cited-tag')
    expect(expired).toContain('<span class="evidence-kind">性能</span>')
    expect(expired).toContain('<dt>失效日期</dt><dd>2020-12-31</dd>')
    expect(expired).toContain('<dt>适用性</dt><dd>不适用：证据已于 2020-12-31 失效</dd>')
    expect(expired).not.toContain('cited-tag')
  })

  it('shows the keyword, vector and fused ranks, leaving out a path that did not return the candidate', () => {
    const [cited, noScope, expired] = rows(withEvidence())
    for (const row of [cited, noScope, expired]) {
      expect(row).toContain('<span>向量 #')
      expect(row).toContain('<span>融合 #')
    }
    expect(cited).toContain('<span>关键词 #1</span><span>向量 #2</span><span>融合 #1</span>')
    // 关键词路没有召回它（名次为 null）：不写关键词名次，也不编一个。
    expect(expired).toContain('<span>向量 #3</span><span>融合 #3</span>')
    expect(expired).not.toContain('关键词 #')
    expect(cited).not.toContain('rerank-pill')
  })

  it('shows the body text only for a cited candidate, taken from the evidence link', () => {
    const [cited, noScope] = rows(withEvidence())
    expect(cited).toContain('<p class="candidate-text">产品的技术数据与试验结果。</p>')
    expect(noScope).not.toContain('candidate-text')
  })

  it('cuts the cited text at 500 characters even if the API returned more', () => {
    const html = render({ suggestions: [suggestion({ evidence_links: [{ ...APPLICABLE, text: '长'.repeat(600) }] })] })
    expect(html).toContain(`<p class="candidate-text">${'长'.repeat(500)}</p>`)
  })

  it('orders by the rerank rank once the rerank was applied, and labels the rank and the reason the model gave', () => {
    const html = withEvidence({ rerank_status: 'applied', candidates: [
      { ...APPLICABLE, rerank_rank: 3, reason: '假模型：与需求相关' }, { ...NO_SCOPE, rerank_rank: 2, reason: '假模型：缺少范围' }, { ...EXPIRED, rerank_rank: 1, reason: '假模型：已过期' },
    ] })
    const [first, second, third] = rows(html)
    expect(first).toContain('温升试验报告')
    expect(second).toContain('报价单')
    expect(third).toContain('S13-240 产品数据表')
    expect(html).toContain('<span class="rerank-pill">LLM 重排 #1</span>')
    expect(html).toContain('<span class="rerank-pill">LLM 重排 #3</span>')
    expect(html).toContain('<p class="rerank-reason">LLM：假模型：与需求相关</p>')
    expect(html).toContain('<small>LLM 重排已应用</small>')
  })

  it('keeps the fused order and says so when the rerank was rejected', () => {
    const html = withEvidence({ rerank_status: 'rejected', rerank_error: `重排结果引用了候选之外的证据：${FORGED}` })
    expect(rows(html)[0]).toContain('S13-240 产品数据表')
    expect(html).toContain('<small>LLM 重排已拒收</small>')
    // 后端的重排校验给出的原因已经是完整的一句话（"重排结果引用了候选之外的证据：…"），前面不再重复"重排结果"。
    expect(html).toContain(`重排没有采用：重排结果引用了候选之外的证据：${FORGED}。下面按融合排序列出。`)
    expect(html).not.toContain('LLM 重排 #')
  })

  it('names a historical requirement as such and shows its scope, approval time and revision', () => {
    const html = render({ suggestions: [suggestion({ retrieval_snapshot: snapshot({ embedding: { provider: 'openai_compatible', model: 'text-embedding', dimension: 1024 }, candidates: [candidate({ ref: 'requirement:abcd', kind: 'historical_requirement', title: '变压器应满足技术要求', source_ref: '规范书.txt · 第 1 页 · 块 3', scope: { 来源文档: '规范书.txt' }, valid_from: '2026-12-10T08:30:00', version: '修订 2' })] }) })] })
    expect(html).toContain('<span class="evidence-kind">历史需求</span>')
    expect(html).toContain('<dt>适用范围</dt><dd>来源文档：规范书.txt</dd>')
    // 生效日期是批准时间：换算成本地时间写到分钟（期望值用不带时区的本地时间构造，与机器时区无关），不是原样的 ISO 时间戳。
    expect(html).toContain('<dt>生效日期</dt><dd>2026-12-10 08:30</dd>')
    expect(html).not.toContain('2026-12-10T08:30')
    expect(html).toContain('<dt>版本</dt><dd>修订 2</dd>')
    expect(html).not.toContain('本地哈希向量只用于链路联调')
  })

  it('shows — for a candidate without a version instead of leaving the row out', () => {
    const html = render({ suggestions: [suggestion({ retrieval_snapshot: snapshot({ candidates: [candidate({ version: '' })] }) })] })
    expect(html).toContain('<dt>版本</dt><dd>—</dd>')
  })

  it('says the local hash vectors are for wiring only, and passes on the vector warning of the snapshot', () => {
    expect(withEvidence()).toContain('本地哈希向量只用于链路联调，不代表语义召回质量。')
    expect(withEvidence({ vector_warning: '当前 Embedding 提供者下还没有向量' })).toContain('向量路为空：当前 Embedding 提供者下还没有向量')
  })

  it('marks no row while the API reports nothing unusable', () => {
    const html = withEvidence()
    expect(html).not.toContain('unusable-tag')
    expect(html).not.toContain('data-unusable="true"')
    expect(html.match(/data-unusable="false"/g)).toHaveLength(3)
    expect(html).not.toContain('生成时')
  })

  // 复审第 7 条：以前没有候选时整个证据块都不渲染，"向量路为空"的说明跟着看不到，而检索页在同样的情况下有提示。
  it('renders the evidence block with the vector warning even when nothing was retrieved', () => {
    const warning = '当前没有由 local-hash-v1 建立的向量索引，这次只做了关键词检索。'
    const html = render({ suggestions: [suggestion({ evidence_links: [], retrieval_snapshot: snapshot({ candidates: [], vector_warning: warning }) })] })
    expect(html).toContain('<span>检索到的证据（0 条，0 条可用）</span>')
    expect(html).toContain(`<p class="compliance-note">向量路为空：${warning}</p>`)
    expect(html).toContain('<p class="compliance-note">这次检索没有召回任何证据。</p>')
    expect(html).toContain('本地哈希向量只用于链路联调，不代表语义召回质量。')
    expect(rows(html)).toHaveLength(0)
    // 用的是外部向量时没有本地哈希那一句，向量路为空的提示照样有。
    const external = render({ suggestions: [suggestion({ evidence_links: [], retrieval_snapshot: snapshot({ candidates: [], vector_warning: warning, embedding: { provider: 'openai_compatible', model: 'text-embedding', dimension: 1024 } }) })] })
    expect(external).toContain(`<p class="compliance-note">向量路为空：${warning}</p>`)
    expect(external).not.toContain('本地哈希向量')
  })

  // 复审第 3、6 条：快照里的"可用"是生成那一刻的判断。接口说被引用的证据此刻已不能作为依据时，标出是哪一条、现在为什么。
  it('marks the cited evidence that can no longer be used and says the usable count was true at generation time', () => {
    const REVOKED = '证据已撤销，不能作为依据'
    const html = render({ suggestions: [suggestion({ retrieval_snapshot: snapshot({ candidates: [APPLICABLE, NO_SCOPE, EXPIRED] }), unusable_evidence: [{ ref: APPLICABLE.ref, reason: REVOKED }] })] })
    expect(html).toContain('<span>检索到的证据（3 条，生成时 1 条可用，其中 1 条现已不能作为依据）</span>')
    const [cited, noScope, expired] = rows(html)
    expect(html).toContain('<li class="evidence-candidate unusable" data-applicable="true" data-cited="true" data-unusable="true">')
    expect(cited).toContain('<span class="cited-tag">已引用</span><span class="unusable-tag">现已不能作为依据</span>')
    expect(cited).toContain(`<dt>适用性</dt><dd>生成时可用；现在：${REVOKED}</dd>`)
    // 没被引用的候选不归这个字段管：照生成时的状态显示，不标。
    for (const row of [noScope, expired]) {
      expect(row.startsWith(' inapplicable" data-applicable="false" data-cited="false" data-unusable="false">')).toBe(true)
      expect(row).not.toContain('unusable-tag')
    }
    expect(noScope).toContain('<dt>适用性</dt><dd>不适用：缺少适用范围或日期，不能作为依据</dd>')
  })
})

describe('CompliancePanel 的任务状态', () => {
  it('shows what a running job is doing and its real call counts against the planned maximum, with a way to cancel it', () => {
    const html = render({ job: job({ stage: 'suggesting', llm_calls: 1, units_total: 2 }) })
    expect(html).toContain('role="status" aria-label="建议任务状态" data-job-status="running"')
    expect(html).toContain('<span>模型生成建议中</span>')
    expect(html).toContain('<p class="compliance-job-meta">模型调用 1 次（计划最多 2 次）</p>')
    expect(html).toContain(button('取消建议任务'))
    // 任务在进行：不能再建一个。
    expect(html).toContain(`<button class="button button-primary" disabled="">${button('生成符合性建议')}`)
  })

  it('says 正在取消 and drops the cancel button once the cancellation was requested', () => {
    const html = render({ job: job({ cancel_requested: true }) })
    expect(html).toContain('<span>正在取消</span>')
    expect(html).not.toContain(button('取消建议任务'))
  })

  it('hides the line once the job produced a suggestion, and shows a job that ended without one', () => {
    const done = render({ suggestions: [suggestion()], job: job({ status: 'needs_review', stage: null, llm_calls: 1 }) })
    expect(done).not.toContain('建议任务状态')
    const failed = render({ suggestions: [], job: job({ status: 'failed', stage: null, error_code: 'llm_call_failed', error: '第 1 次调用失败：模型服务返回 500', llm_calls: 1 }) })
    expect(failed).toContain('data-job-status="failed"')
    expect(failed).toContain('<span>分析失败</span>')
    expect(failed).toContain('第 1 次调用失败：模型服务返回 500')
    expect(failed).toContain('模型调用 1 次（计划最多 2 次）')
    expect(failed).not.toContain(button('取消建议任务'))
  })

  it('shows the other stages and ends by their real names', () => {
    expect(render({ job: job({ status: 'queued', stage: null }) })).toContain('<span>排队中</span>')
    expect(render({ job: job({ stage: 'reranking' }) })).toContain('<span>模型重排中</span>')
    expect(render({ job: job({ status: 'validating', stage: null }) })).toContain('<span>校验并写入</span>')
    const cancelled = render({ job: job({ status: 'cancelled', cancel_requested: true }) })
    expect(cancelled).toContain('<span>已取消</span>')
    expect(cancelled).toContain('任务已取消，没有写入任何建议。')
    expect(render({ job: job({ status: 'interrupted', error: '服务重启时任务仍在进行中' }) })).toContain('<span>已中断</span>')
  })
})

describe('接受与驳回表单', () => {
  const form = { note: '', status: 'partial' as const, deviation: '偏差说明', clarifications: '请澄清适用型号', assumptions: '假设产品资料适用于本项目' }
  const renderAccept = (overrides: Partial<AcceptForm> = {}, extra: { busy?: boolean; error?: string; unusable?: number } = {}) => plain(renderToStaticMarkup(<SuggestionAcceptForm form={{ ...form, ...overrides }} busy={extra.busy ?? false} error={extra.error ?? ''} unusable={extra.unusable ?? 0} onChange={() => undefined} onConfirm={() => undefined} onCancel={() => undefined} />))

  it('has the five controls in order, the status preselected, and its two buttons', () => {
    const html = renderAccept()
    const positions = ['>接受备注<', '>建议状态<', '>偏差<', '>澄清问题<', '>假设<'].map(marker => html.indexOf(marker))
    expect(positions.every(position => position >= 0)).toBe(true)
    expect([...positions].sort((left, right) => left - right)).toEqual(positions)
    expect(html).toContain('<option value="partial" selected="">部分符合</option>')
    expect(html).toContain(button('确认接受建议'))
    expect(html).toContain('>取消接受建议</button>')
    expect(html).not.toContain('disabled=""')
  })

  it('refuses to submit more than 10 items or an item longer than 500 characters, and says why', () => {
    const tooMany = renderAccept({ clarifications: Array.from({ length: 11 }, (_, index) => `问题 ${index}`).join('\n') })
    expect(tooMany).toContain('澄清问题最多 10 条（现在是 11 条）。')
    expect(tooMany).toContain(`<button class="button button-primary" disabled="">${button('确认接受建议')}`)
    const tooLong = renderAccept({ assumptions: '长'.repeat(501) })
    expect(tooLong).toContain('假设每条不超过 500 字。')
    expect(tooLong).toContain(`<button class="button button-primary" disabled="">${button('确认接受建议')}`)
    expect(renderAccept({ clarifications: Array.from({ length: 10 }, (_, index) => `问题 ${index}`).join('\n') })).not.toContain('最多 10 条')
  })

  // 复审第 1、6 条：被引用的证据此刻已不能作为依据时，后端只放行"确认为待判断"（这个结论不依赖证据），别的结论是 409。
  it('refuses to confirm anything but 待判断 while the cited evidence can no longer be used, and says what to do', () => {
    const blocked = renderAccept({}, { unusable: 1 })
    expect(blocked).toContain('<p class="form-hint">所引用的证据里有 1 条此刻已不能作为依据：不能据此判定为“部分符合”。可以把建议状态改成“待判断”后确认，或者取消后重新生成建议。</p>')
    expect(blocked).toContain(`<button class="button button-primary" disabled="">${button('确认接受建议')}`)
    const asUnknown = renderAccept({ status: 'unknown' }, { unusable: 1 })
    expect(asUnknown).not.toContain('此刻已不能作为依据')
    expect(asUnknown).not.toContain('disabled=""')
    expect(renderAccept({ status: 'met' }, { unusable: 2 })).toContain('所引用的证据里有 2 条此刻已不能作为依据：不能据此判定为“符合”。')
    expect(renderAccept({ status: 'met' })).not.toContain('此刻已不能作为依据')
  })

  it('disables both buttons while the request is on its way and shows the error of the last attempt', () => {
    const html = renderAccept({}, { busy: true, error: '建议所依赖的证据已失效，不能接受：请重新生成建议' })
    expect(html).toContain(`<button class="button button-primary" disabled="">${button('确认接受建议')}`)
    expect(html).toContain('<button class="button button-quiet" disabled="">取消接受建议</button>')
    expect(html).toContain('建议所依赖的证据已失效，不能接受：请重新生成建议')
  })

  it('needs a reason before 确认驳回建议 can be clicked', () => {
    const renderReject = (reason: string) => plain(renderToStaticMarkup(<SuggestionRejectForm reason={reason} busy={false} error="" onChange={() => undefined} onConfirm={() => undefined} onCancel={() => undefined} />))
    for (const blank of ['', '   ']) {
      const html = renderReject(blank)
      expect(html).toContain('>驳回建议原因<')
      expect(html).toContain(`<button class="button button-danger" disabled="">${button('确认驳回建议')}`)
    }
    const filled = renderReject('证据已过期')
    expect(filled).toContain(`<button class="button button-danger">${button('确认驳回建议')}`)
    expect(filled).toContain('>取消驳回建议</button>')
  })
})
