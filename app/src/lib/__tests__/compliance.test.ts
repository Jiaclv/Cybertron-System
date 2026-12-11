import { describe, expect, it } from 'vitest'
import type { AnalysisJob, ComplianceSuggestion, RerankJobResult, RetrievalCandidate, RetrievalSnapshot, SearchHit } from '../../types'
import {
  COMPLIANCE_STAGE_LABELS, DECISION_LABELS, EVIDENCE_KIND_LABELS, RERANK_STATUS_LABELS, acceptFormOf, acceptOverrides, applicabilityNow, applicabilityText, complianceJobStatusLabel, evidenceCountText,
  complianceResultOf, dateText, decisionText, evidenceKindLabel, explainWithoutModel, formatScope, listOf, linesOf, listIssue, mergeRerank, orderedCandidates, rerankResultOf,
  staleEvidenceText, unusableOf, validationErrorText, type AcceptForm,
} from '../compliance'

const FORGED = 'evidence:00000000-0000-0000-0000-000000000000'

function candidate(overrides: Partial<RetrievalCandidate> = {}): RetrievalCandidate {
  return {
    ref: 'evidence:11111111-1111-1111-1111-111111111111', kind: 'product_data', title: 'S13-240 产品数据表', source_ref: '产品数据表 S13-240 · 第 3 页',
    scope: { 型号: 'S13-240' }, valid_from: '2026-01-01', valid_until: null, version: '1', applicable: true, inapplicable_reason: null,
    keyword_rank: 1, vector_rank: 2, fused_rank: 1, rerank_rank: null, reason: null, cited: true, ...overrides,
  }
}

function snapshot(overrides: Partial<RetrievalSnapshot> = {}): RetrievalSnapshot {
  return {
    query: '变压器应满足技术要求', requirement_revision: 1, retrieved_at: '2026-12-11T02:00:00Z', limit: 8,
    embedding: { provider: 'local', model: 'local-hash-v1', dimension: 256 }, keyword_rank: {}, vector_rank: {}, fused_rank: [],
    rerank_status: 'skipped', rerank_error: null, vector_warning: null, candidates: [candidate()], ...overrides,
  }
}

function suggestion(overrides: Partial<ComplianceSuggestion> = {}): ComplianceSuggestion {
  return {
    id: 's1', requirement_id: 'r1', job_id: 'j1', status: 'partial', validation_status: 'accepted', validation_errors: [],
    evidence_links: [{ ...candidate(), text: '正文' }], assumptions: ['假设产品资料适用于本项目'], deviation: '偏差说明', clarifications: ['请澄清适用型号'],
    reason_summary: '理由摘要', retrieval_snapshot: snapshot(), rerank_status: 'skipped', rerank_error: null, model: 'fake-chat',
    prompt_version: 'compliance-v1', reasoning_effort: 'max', decision: 'pending', decision_note: '', decided_at: null,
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

function hit(id: string): SearchHit {
  return {
    requirement: { id, document_id: 'd1', document_name: '规范书.txt', source_locator: '第 1 页 · 块 3', original_text: `句子 ${id}`, normalized_text: `句子 ${id}`, category: '性能参数', discipline: '电磁与损耗', mandatory: true, risk: 'low', compliance_status: 'unknown', workflow_state: 'approved', owner: '', review_note: '', revision: 1, extraction_method: 'x', page: 1, block_ids: ['b3'], source: 'rules', needs_review: false, review_reason: null, modality: null, risk_type: null, risk_reason: null, confidence: null, model: null, prompt_version: null, parameters: [], standards: [], uncertainty_reason: null, human_edited: false },
    score: 0.0164, lexical_rank: 1, semantic_rank: 1, match_mode: '混合',
  }
}

describe('中文名', () => {
  it('names every evidence kind, including the historical requirement, and shows an unknown kind as it is', () => {
    expect(Object.keys(EVIDENCE_KIND_LABELS).sort()).toEqual(['delivery', 'historical_requirement', 'performance', 'price', 'product_data', 'product_version', 'regulation', 'standard_clause'])
    expect(EVIDENCE_KIND_LABELS).toMatchObject({ historical_requirement: '历史需求', product_data: '产品资料', standard_clause: '标准条目', price: '价格', delivery: '交期', regulation: '法规', performance: '性能', product_version: '产品版本' })
    expect(evidenceKindLabel('price')).toBe('价格')
    expect(evidenceKindLabel('something_new')).toBe('something_new')
  })

  it('names the decisions, the stages and the rerank statuses', () => {
    expect(DECISION_LABELS).toEqual({ pending: '待处理', accepted: '已接受', rejected: '已驳回', superseded: '已取代' })
    expect(COMPLIANCE_STAGE_LABELS).toEqual({ retrieving: '正在检索证据', reranking: '模型重排中', suggesting: '模型生成建议中' })
    expect(RERANK_STATUS_LABELS).toEqual({ applied: 'LLM 重排已应用', rejected: 'LLM 重排已拒收', skipped: '未启用 LLM 重排' })
  })
})

describe('validationErrorText', () => {
  it('turns the reason code into its Chinese wording and keeps the detail after it', () => {
    expect(validationErrorText(`evidence_ref_unknown: ${FORGED}`)).toBe(`引用了候选之外的证据 ID：${FORGED}`)
    expect(validationErrorText('evidence_not_applicable: evidence:expired')).toBe('引用了不适用的证据：evidence:expired')
    expect(validationErrorText('status_without_evidence: met')).toBe('没有证据引用却给出符合性结论：met')
  })

  it('splits at the first colon only, so a detail that is itself an evidence reference stays whole', () => {
    // 全角冒号也可能出现；证据引用里自带冒号，不能被当成第二个"原因码: 详情"。
    expect(validationErrorText(`evidence_ref_unknown：${FORGED}`)).toBe(`引用了候选之外的证据 ID：${FORGED}`)
  })

  it('shows a bare code as its wording and an unknown reason as it came', () => {
    expect(validationErrorText('status_without_evidence')).toBe('没有证据引用却给出符合性结论')
    expect(validationErrorText('evidence_ref_unknown:   ')).toBe('引用了候选之外的证据 ID')
    expect(validationErrorText('new_code: something')).toBe('new_code: something')
    expect(validationErrorText('模型输出无法解析')).toBe('模型输出无法解析')
  })
})

describe('formatScope 与 applicabilityText', () => {
  it('writes the scope as 键：值 · 键：值', () => {
    expect(formatScope({ 型号: 'S13-240', 地区: '华东' })).toBe('型号：S13-240 · 地区：华东')
    expect(formatScope({ 来源文档: '规范书.txt' })).toBe('来源文档：规范书.txt')
  })

  it('writes — when there is no scope at all', () => {
    for (const scope of [{}, null, undefined, '型号', ['S13-240']]) expect(formatScope(scope)).toBe('—')
  })

  it('does not invent a reason for an inapplicable candidate: it shows the one the backend gave, or just 不适用', () => {
    expect(applicabilityText(candidate())).toBe('可用')
    expect(applicabilityText(candidate({ applicable: false, inapplicable_reason: '缺少适用范围或日期，不能作为依据' }))).toBe('不适用：缺少适用范围或日期，不能作为依据')
    expect(applicabilityText(candidate({ applicable: false, inapplicable_reason: '证据已于 2020-12-31 失效' }))).toBe('不适用：证据已于 2020-12-31 失效')
    expect(applicabilityText(candidate({ applicable: false, inapplicable_reason: null }))).toBe('不适用')
    expect(applicabilityText(candidate({ applicable: false, inapplicable_reason: '  ' }))).toBe('不适用')
  })
})

// 快照里的"是否适用"是生成那一刻的判断；被引用的证据现在还能不能用，以接口按读取这一刻给的 unusable_evidence 为准。
describe('unusableOf', () => {
  const REVOKED = '证据已撤销，不能作为依据'

  it('maps each ref the API reports as unusable right now to its reason, keeping the last entry of a repeated ref', () => {
    const unusable = unusableOf({ unusable_evidence: [
      { ref: 'evidence:a', reason: REVOKED },
      { ref: 'requirement:b', reason: '历史需求已不再批准，不能作为依据' },
      { ref: 'evidence:a', reason: '证据已删除，不能作为依据' },
    ] })
    expect([...unusable]).toEqual([['evidence:a', '证据已删除，不能作为依据'], ['requirement:b', '历史需求已不再批准，不能作为依据']])
    expect(unusableOf({ unusable_evidence: [] }).size).toBe(0)
  })

  // 接口没有这个字段（旧数据），或者直接改库留下了 null：按生成时的状态显示。判断不在界面这边重做。
  it('treats a missing, null or malformed list as empty and skips the entries that carry no usable ref', () => {
    for (const value of [undefined, null, 'x', {}]) expect(unusableOf({ unusable_evidence: value as unknown as { ref: string; reason: string }[] }).size).toBe(0)
    const partial = unusableOf({ unusable_evidence: [null, 3, { reason: 'x' }, { ref: '' }, { ref: 7 }, { ref: 'evidence:ok' }] as unknown as { ref: string; reason: string }[] })
    expect([...partial]).toEqual([['evidence:ok', '此刻已不能作为依据']])
  })
})

describe('evidenceCountText', () => {
  it('keeps the plain count while every cited evidence item can still be used, also when nothing was retrieved', () => {
    expect(evidenceCountText(3, 1, 0)).toBe('检索到的证据（3 条，1 条可用）')
    expect(evidenceCountText(0, 0, 0)).toBe('检索到的证据（0 条，0 条可用）')
  })

  // 复审第 3 条：证据撤销之后卡片还写着"2 条可用"，看不出是哪一条。可用写成生成那一刻的判断，再写出现在不能用的条数。
  it('says that usable means at generation time, and how many cited items can no longer be used, once one of them cannot', () => {
    expect(evidenceCountText(2, 2, 1)).toBe('检索到的证据（2 条，生成时 2 条可用，其中 1 条现已不能作为依据）')
    expect(evidenceCountText(5, 3, 2)).toBe('检索到的证据（5 条，生成时 3 条可用，其中 2 条现已不能作为依据）')
  })
})

describe('applicabilityNow', () => {
  const REVOKED = '证据已撤销，不能作为依据'

  it('writes the generation-time verdict alone while the API has nothing to add', () => {
    expect(applicabilityNow(candidate(), undefined)).toBe('可用')
    expect(applicabilityNow(candidate({ applicable: false, inapplicable_reason: '缺少适用范围或日期，不能作为依据' }), undefined)).toBe('不适用：缺少适用范围或日期，不能作为依据')
  })

  it('adds the reason the API gives for right now after the generation-time verdict', () => {
    expect(applicabilityNow(candidate(), REVOKED)).toBe(`生成时可用；现在：${REVOKED}`)
    expect(applicabilityNow(candidate({ applicable: false, inapplicable_reason: '缺少适用范围或日期，不能作为依据' }), REVOKED)).toBe(`生成时不适用：缺少适用范围或日期，不能作为依据；现在：${REVOKED}`)
  })
})

describe('staleEvidenceText', () => {
  it('tells a pending suggestion how it can still be handled, because accepting the model verdict as it is gets refused', () => {
    expect(staleEvidenceText(suggestion(), 1)).toBe('所引用的证据里有 1 条此刻已不能作为依据（证据列表里已标出）：照模型给的结论接受会被拒绝。可以把建议状态改成“待判断”后确认，或者重新生成建议。')
    expect(staleEvidenceText(suggestion(), 2)).toContain('所引用的证据里有 2 条此刻已不能作为依据')
  })

  // 已接受的建议把结论写进了正式符合性：它依赖的证据没有了，要请人重新判断（撤销之外的原因不会让需求带上"需复核"）。
  it('asks for the compliance to be judged again when the evidence under an accepted conclusion is gone', () => {
    expect(staleEvidenceText(suggestion({ decision: 'accepted' }), 1)).toBe('这条结论引用的证据里有 1 条此刻已不能作为依据（证据列表里已标出），请重新判断符合性。')
  })

  // 已经失效的建议有自己的一行；被门 C 拒收、已驳回、已取代的建议不再影响任何结论：都不重复写。
  it('writes nothing for the suggestions the unusable evidence has no consequence for', () => {
    expect(staleEvidenceText(suggestion(), 0)).toBe('')
    expect(staleEvidenceText(suggestion({ decision: 'accepted' }), 0)).toBe('')
    expect(staleEvidenceText(suggestion({ invalidated_at: '2026-12-11T03:00:00Z' }), 1)).toBe('')
    expect(staleEvidenceText(suggestion({ validation_status: 'rejected' }), 1)).toBe('')
    expect(staleEvidenceText(suggestion({ decision: 'rejected' }), 1)).toBe('')
    expect(staleEvidenceText(suggestion({ decision: 'superseded' }), 1)).toBe('')
  })
})

describe('dateText', () => {
  it('shows the YYYY-MM-DD dates of evidence items as they are, and — when there is none', () => {
    expect(dateText('2026-01-01')).toBe('2026-01-01')
    expect(dateText('2020-12-31')).toBe('2020-12-31')
    for (const value of [null, undefined, '']) expect(dateText(value)).toBe('—')
  })

  // 历史需求的生效日期是批准时间：后端给的是带时区的 ISO 时间戳（例如 2026-12-11T04:47:13.468624+00:00）。
  it('turns the approval time of a historical requirement into local time, to the minute', () => {
    // 期望值用不带时区的本地时间构造，断言与机器所在的时区无关。
    expect(dateText(new Date(2026, 11, 10, 8, 30).toISOString())).toBe('2026-12-10 08:30')
    expect(dateText('2026-12-10T08:30:00')).toBe('2026-12-10 08:30')
    // 过了午夜的时间戳换算后日期也跟着变，不是只截取前 10 个字符。
    const justAfterMidnight = new Date(2026, 0, 2, 0, 5)
    expect(dateText(justAfterMidnight.toISOString())).toBe('2026-01-02 00:05')
    expect(dateText(justAfterMidnight.toISOString()).startsWith('2026-01-02')).toBe(true)
  })

  it('shows a value it cannot read as it came, instead of inventing a date', () => {
    expect(dateText('not-a-date-at-all')).toBe('not-a-date-at-all')
  })
})

describe('orderedCandidates', () => {
  const fused = [
    candidate({ ref: 'evidence:a', fused_rank: 1 }),
    candidate({ ref: 'evidence:b', fused_rank: 2 }),
    candidate({ ref: 'evidence:c', fused_rank: 3 }),
  ]

  it('keeps the fused order when no rerank was applied, whatever rerank ranks are stored', () => {
    const reranked = fused.map((item, index) => ({ ...item, rerank_rank: 3 - index }))
    expect(orderedCandidates(snapshot({ candidates: reranked, rerank_status: 'rejected' })).map(item => item.ref)).toEqual(['evidence:a', 'evidence:b', 'evidence:c'])
    expect(orderedCandidates(snapshot({ candidates: reranked, rerank_status: 'skipped' })).map(item => item.ref)).toEqual(['evidence:a', 'evidence:b', 'evidence:c'])
  })

  it('orders by the rerank rank once it was applied, with candidates the model left out after them in fused order', () => {
    const candidates = [
      candidate({ ref: 'evidence:a', fused_rank: 1, rerank_rank: 3 }),
      candidate({ ref: 'evidence:b', fused_rank: 2, rerank_rank: null }),
      candidate({ ref: 'evidence:c', fused_rank: 3, rerank_rank: 1 }),
      candidate({ ref: 'evidence:d', fused_rank: 4, rerank_rank: null }),
    ]
    expect(orderedCandidates(snapshot({ candidates, rerank_status: 'applied' })).map(item => item.ref)).toEqual(['evidence:c', 'evidence:a', 'evidence:b', 'evidence:d'])
  })

  it('treats a missing snapshot or missing candidates as an empty list and never mutates the snapshot', () => {
    expect(orderedCandidates(null)).toEqual([])
    expect(orderedCandidates(snapshot({ candidates: undefined as unknown as RetrievalCandidate[] }))).toEqual([])
    const before = JSON.stringify(fused)
    orderedCandidates(snapshot({ candidates: fused.map((item, index) => ({ ...item, rerank_rank: 3 - index })), rerank_status: 'applied' }))
    expect(JSON.stringify(fused)).toBe(before)
  })
})

describe('mergeRerank', () => {
  const hits = [hit('r1'), hit('r2'), hit('r3')]
  const entry = (requirement_id: string, rerank_rank: number, applicable: boolean, reason: string | null = '假模型：与需求相关') => ({ requirement_id, rerank_rank, applicable, reason })

  it('returns the hits untouched unless the rerank was applied', () => {
    const rejected: RerankJobResult = { items: [entry('r3', 1, true)], rerank_status: 'rejected', rerank_error: 'evidence_ref_unknown: x' }
    expect(mergeRerank(hits, rejected)).toBe(hits)
    const skipped: RerankJobResult = { items: [], rerank_status: 'skipped', rerank_error: null }
    expect(mergeRerank(hits, skipped)).toBe(hits)
  })

  it('orders by rerank rank, carries the applicability and reason, and puts what the model left out after them in their old order', () => {
    const applied: RerankJobResult = { items: [entry('r2', 2, false, '假模型：型号不符'), entry('r3', 1, true)], rerank_status: 'applied', rerank_error: null }
    const merged = mergeRerank(hits, applied)
    expect(merged.map(item => [item.requirement.id, item.rerank_rank, item.rerank_applicable, item.rerank_reason])).toEqual([
      ['r3', 1, true, '假模型：与需求相关'], ['r2', 2, false, '假模型：型号不符'], ['r1', undefined, undefined, undefined],
    ])
    // 没入榜的那一条保持原样：排名字段还是检索给的，不编造重排信息。
    expect(merged[2]).toEqual(hits[0])
    expect(hits.map(item => item.requirement.id)).toEqual(['r1', 'r2', 'r3'])
  })

  it('ignores a result entry that names a requirement which is not among the hits', () => {
    const applied: RerankJobResult = { items: [entry('elsewhere', 1, true), entry('r1', 2, true)], rerank_status: 'applied', rerank_error: null }
    expect(mergeRerank(hits, applied).map(item => item.requirement.id)).toEqual(['r1', 'r2', 'r3'])
  })
})

/** 任务对象上的 result 是几种任务共用的字段：测试按接口可能给出的任何形状造它。 */
const raw = (value: unknown) => value as AnalysisJob['result']

describe('任务结果的收窄', () => {
  it('reads the result of a compliance job', () => {
    expect(complianceResultOf(job({ status: 'needs_review', result: { suggestion_id: 's1', status: 'partial', validation_status: 'accepted' } as unknown as AnalysisJob['result'] })))
      .toEqual({ suggestion_id: 's1', status: 'partial', validation_status: 'accepted' })
  })

  it('refuses anything that is not that shape: no result, an extraction result, a wrong status', () => {
    expect(complianceResultOf(job({ result: null }))).toBeNull()
    expect(complianceResultOf(job({ result: { run_id: 'run1', requirements_created: 3, duplicates_existing: 0, needs_review: 0 } }))).toBeNull()
    expect(complianceResultOf(job({ result: { suggestion_id: 's1', status: 'maybe', validation_status: 'accepted' } as unknown as AnalysisJob['result'] }))).toBeNull()
    expect(complianceResultOf(job({ result: { suggestion_id: 's1', status: 'met', validation_status: 'unknown' } as unknown as AnalysisJob['result'] }))).toBeNull()
    expect(complianceResultOf(job({ result: raw('accepted') }))).toBeNull()
  })

  it('reads the result of a rerank job', () => {
    expect(rerankResultOf(job({ result: { items: [{ requirement_id: 'r2', rerank_rank: 2, applicable: false, reason: '型号不符' }, { requirement_id: 'r1', rerank_rank: 1, applicable: true, reason: null }], rerank_status: 'applied', rerank_error: null } as unknown as AnalysisJob['result'] })))
      .toEqual({ items: [{ requirement_id: 'r2', rerank_rank: 2, applicable: false, reason: '型号不符' }, { requirement_id: 'r1', rerank_rank: 1, applicable: true, reason: null }], rerank_status: 'applied', rerank_error: null })
  })

  it('refuses a rerank result whose shape is wrong', () => {
    expect(rerankResultOf(job({ result: null }))).toBeNull()
    expect(rerankResultOf(job({ result: raw({ items: [], rerank_status: 'maybe', rerank_error: null }) }))).toBeNull()
    expect(rerankResultOf(job({ result: raw({ items: 'r1', rerank_status: 'applied', rerank_error: null }) }))).toBeNull()
    expect(rerankResultOf(job({ result: raw({ items: [{ requirement_id: 'r1', applicable: true, reason: '' }], rerank_status: 'applied', rerank_error: null }) }))).toBeNull()
    expect(rerankResultOf(job({ result: raw({ items: [{ requirement_id: 'r1', rerank_rank: 'one', applicable: true, reason: '' }], rerank_status: 'applied', rerank_error: null }) }))).toBeNull()
    expect(rerankResultOf(job({ result: raw({ items: [], rerank_status: 'applied', rerank_error: 5 }) }))).toEqual({ items: [], rerank_status: 'applied', rerank_error: null })
  })
})

describe('complianceJobStatusLabel', () => {
  it('says what the job is doing from its stage while it runs, and never estimates progress', () => {
    expect(complianceJobStatusLabel(job({ status: 'queued', stage: null }))).toBe('排队中')
    expect(complianceJobStatusLabel(job({ status: 'running', stage: 'retrieving' }))).toBe('正在检索证据')
    expect(complianceJobStatusLabel(job({ status: 'running', stage: 'reranking' }))).toBe('模型重排中')
    expect(complianceJobStatusLabel(job({ status: 'running', stage: 'suggesting' }))).toBe('模型生成建议中')
    expect(complianceJobStatusLabel(job({ status: 'validating', stage: null }))).toBe('校验并写入')
  })

  it('names the four ways a job ends', () => {
    expect(complianceJobStatusLabel(job({ status: 'needs_review', stage: null }))).toBe('分析完成')
    expect(complianceJobStatusLabel(job({ status: 'failed', stage: null }))).toBe('分析失败')
    expect(complianceJobStatusLabel(job({ status: 'cancelled', stage: null }))).toBe('已取消')
    expect(complianceJobStatusLabel(job({ status: 'interrupted', stage: null }))).toBe('已中断')
  })

  it('says 正在取消 once the cancellation was requested, until the job really ends', () => {
    expect(complianceJobStatusLabel(job({ status: 'running', stage: 'suggesting', cancel_requested: true }))).toBe('正在取消')
    expect(complianceJobStatusLabel(job({ status: 'cancelled', cancel_requested: true }))).toBe('已取消')
  })

  it('falls back to 进行中 when a running job carries no known stage', () => {
    expect(complianceJobStatusLabel(job({ status: 'running', stage: null }))).toBe('进行中')
  })
})

describe('decisionText', () => {
  it('shows the note of an accepted suggestion and the reason of a rejected one', () => {
    expect(decisionText(suggestion({ decision: 'accepted', decision_note: '经核对产品数据表' }))).toBe('已接受 · 备注：经核对产品数据表')
    expect(decisionText(suggestion({ decision: 'accepted', decision_note: '' }))).toBe('已接受')
    expect(decisionText(suggestion({ decision: 'rejected', decision_note: '证据已过期' }))).toBe('已驳回 · 原因：证据已过期')
    expect(decisionText(suggestion({ decision: 'rejected', decision_note: '' }))).toBe('已驳回')
    expect(decisionText(suggestion())).toBe('待处理')
    expect(decisionText(suggestion({ decision: 'superseded' }))).toBe('已取代')
  })
})

describe('接受表单', () => {
  const base = suggestion()

  it('starts from the suggestion: the status is its status, the lists are one item per line, the note is empty', () => {
    expect(acceptFormOf(base)).toEqual({ note: '', status: 'partial', deviation: '偏差说明', clarifications: '请澄清适用型号', assumptions: '假设产品资料适用于本项目' })
    expect(acceptFormOf(suggestion({ clarifications: [], assumptions: [] }))).toMatchObject({ clarifications: '', assumptions: '' })
    expect(linesOf('  第一条 \n\n 第二条\r\n第三条  ')).toEqual(['第一条', '第二条', '第三条'])
  })

  it('sends nothing when nothing was changed: the backend keeps the model values and the audit records no override', () => {
    expect(acceptOverrides(base, acceptFormOf(base))).toEqual({})
  })

  it('sends only the fields that changed, and a note only when it is not blank', () => {
    const form = { ...acceptFormOf(base), note: '  经核对  ', status: 'gap' as const }
    expect(acceptOverrides(base, form)).toEqual({ note: '经核对', status: 'gap' })
    expect(acceptOverrides(base, { ...acceptFormOf(base), note: '   ' })).toEqual({})
  })

  it('treats clearing a list or the deviation as a change and sends the empty value', () => {
    expect(acceptOverrides(base, { ...acceptFormOf(base), clarifications: '', assumptions: '\n ', deviation: '' })).toEqual({ deviation: '', clarifications: [], assumptions: [] })
    expect(acceptOverrides(base, { ...acceptFormOf(base), clarifications: '第一条\n第二条\n第三条' })).toEqual({ clarifications: ['第一条', '第二条', '第三条'] })
  })

  it('does not report a change when only surrounding whitespace of list items differs', () => {
    expect(acceptOverrides(base, { ...acceptFormOf(base), clarifications: ' 请澄清适用型号 ', assumptions: '假设产品资料适用于本项目\n' })).toEqual({})
  })

  it('keeps the same status as "unchanged" even though it is one of the four values', () => {
    expect(acceptOverrides(base, { ...acceptFormOf(base), status: 'partial' })).toEqual({})
  })

  it('explains the list limits the accept endpoint enforces', () => {
    expect(listIssue('澄清问题', Array.from({ length: 10 }, () => 'x'))).toBe('')
    expect(listIssue('澄清问题', Array.from({ length: 11 }, () => 'x'))).toBe('澄清问题最多 10 条（现在是 11 条）。')
    expect(listIssue('假设', ['x'.repeat(500)])).toBe('')
    expect(listIssue('假设', ['x'.repeat(501)])).toBe('假设每条不超过 500 字。')
    expect(listIssue('假设', [])).toBe('')
  })
})

describe('listOf', () => {
  it('returns the array itself, and an empty list for null, undefined or anything that is not an array', () => {
    const items = [1, 2]
    expect(listOf(items)).toBe(items)
    for (const value of [null, undefined, 'x', { length: 2 }]) expect(listOf(value as unknown as number[])).toEqual([])
  })
})

describe('explainWithoutModel', () => {
  const callsOf = () => {
    const calls: string[] = []
    const handlers = { notify: (message: string): void => { calls.push(`notify:${message}`) }, close: () => { calls.push('close') }, navigate: (view: 'modules') => { calls.push(`navigate:${view}`) } }
    return { calls, handlers }
  }

  // 抽屉是模态对话框，渲染在视图之外：不先关掉它，它会一直盖在"模块与接入"上，而只读文字的验收发现不了。
  it('notifies, then closes the dialog, then navigates — in that order', () => {
    const { calls, handlers } = callsOf()
    const message = explainWithoutModel('', '生成符合性建议', handlers)
    expect(message).toBe('未配置模型：请按模块与接入里的说明配置 .env 并重启后再生成符合性建议')
    expect(calls).toEqual([`notify:${message}`, 'close', 'navigate:modules'])
  })

  it('says the configuration is wrong, not missing, when the backend reported an error', () => {
    const { calls, handlers } = callsOf()
    const message = explainWithoutModel('CYBERTRON_LLM_TIMEOUT 必须是数字', '使用 LLM 重排', handlers)
    expect(message).toBe('模型配置有误：请按模块与接入里显示的原因修正 .env 并重启后再使用 LLM 重排')
    expect(calls).toEqual([`notify:${message}`, 'close', 'navigate:modules'])
  })
})

describe('接受表单遇到接口约定之外的数据', () => {
  it('drops list entries that are not strings and treats a null list as empty, so the form still opens', () => {
    const broken = { status: 'met' as const, deviation: '', clarifications: ['a', null, 3] as unknown as string[], assumptions: null as unknown as string[] }
    expect(acceptFormOf(broken)).toEqual({ note: '', status: 'met', deviation: '', clarifications: 'a', assumptions: '' })
    // 原样提交时把这份坏数据规整成合法的列表：这是人工保存动作的一部分，所以算改动。
    const form: AcceptForm = { note: '', status: 'met', deviation: '', clarifications: 'a', assumptions: '' }
    expect(acceptOverrides(broken, form)).toEqual({ clarifications: ['a'] })
  })
})
