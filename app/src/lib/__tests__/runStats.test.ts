import { describe, expect, it } from 'vitest'
import type { ExtractionRun, JobStatus, RunStats } from '../../types'
import { auditActionName, auditDetailText, formatAuditDetail, isAuditWarning, shortId, statusLabels } from '../format'
import { coveragePercent, flaggedCandidates, formatCoverage, totalTokens } from '../runStats'

function run(stats: Partial<RunStats>, llmConfigured = true): ExtractionRun {
  return {
    id: 'run1', document_id: 'd1', mode: 'hybrid', status: 'completed', llm_configured: llmConfigured, model: 'fake', prompt_version: 'extract-v1',
    parser_version: 'docmodel-v1', taxonomy_version: 't1', job_id: null, error: null, created_at: '2026-12-01T00:00:00Z',
    stats: {
      blocks: 0, eligible_blocks: 0, verdicts: {}, units: 0, llm_calls: 0, llm_accepted: 0, llm_rejected: 0, rejected_by_reason: {}, rule_candidates: 0,
      rule_hit_blocks: 0, rule_hits_uncovered_blocks: [], rule_candidates_added: 0, rule_hits_ignored: 0, requirements_created: 0, duplicates_existing: 0,
      needs_review: 0, prompt_tokens: 0, completion_tokens: 0, elapsed_ms: 0, warnings: [],
      ...stats,
    },
  }
}

describe('run statistics shown in the document viewer', () => {
  it('counts only LLM verdicts as judged and reports coverage of eligible blocks', () => {
    const current = run({ eligible_blocks: 8, verdicts: { requirement: 5, not_requirement: 2, uncertain: 1, skipped: 3, needs_ocr: 1, rule_hit: 2 } })
    expect(coveragePercent(current)).toBe(100)
    expect(coveragePercent(run({ eligible_blocks: 9, verdicts: { requirement: 2, missing: 7 } }))).toBe(22)
  })

  it('has no coverage when no model took part, and 0% when nothing was eligible', () => {
    expect(coveragePercent(run({ eligible_blocks: 5 }, false))).toBeNull()
    expect(formatCoverage(run({}, false))).toBe('—')
    expect(coveragePercent(run({ eligible_blocks: 0 }))).toBe(0)
  })

  it('adds flagged existing candidates to newly flagged ones', () => {
    expect(flaggedCandidates(run({ needs_review: 2, needs_review_flagged_existing: 3 }))).toBe(5)
    expect(flaggedCandidates(run({ needs_review: 2 }))).toBe(2)
    expect(totalTokens(run({ prompt_tokens: 120, completion_tokens: 30 }))).toBe(150)
  })
})

describe('audit detail formatting', () => {
  it('labels review field changes in Chinese', () => {
    expect(formatAuditDetail('requirement_updated', JSON.stringify({ compliance_status: 'met', review_note: '已核对' }))).toBe('符合性：符合 · 评审意见：已核对')
  })

  it('explains that a review flag was cleared without printing the raw reason', () => {
    const detail = JSON.stringify({ cleared_review: '规则命中但 LLM 未抽取，请复核是否漏抽' })
    expect(formatAuditDetail('requirement_updated', detail)).toBe('已复核，清除标记')
  })

  it('summarises extraction runs and passes through anything it cannot parse', () => {
    expect(formatAuditDetail('extraction_run', JSON.stringify({ mode: 'hybrid', model: 'fake', created: 3, llm_accepted: 2, llm_rejected: 1, needs_review: 1 }))).toBe('模式 hybrid · fake · 新增 3 条 · LLM 通过 2 · 拒收 1 · 需复核 1')
    expect(formatAuditDetail('document_ingested', '规范书.txt · 14 条需求候选')).toBe('规范书.txt · 14 条需求候选')
    expect(formatAuditDetail('requirement_updated', 'not json')).toBe('not json')
  })

  it('shortens identifiers to the first segment', () => {
    expect(shortId('8ad1df1a-1234-5678-abcd-000000000000')).toBe('8AD1DF1A')
  })
})

describe('analysis job audit events on the overview', () => {
  const created = (fields: object) => JSON.stringify({ job_id: 'j1', job_type: 'extraction', document_id: 'd1', requirement_id: null, ...fields })

  it('names the job status values in Chinese, keeping "待评审" (a job state) apart from "需复核" (a flag on a candidate)', () => {
    const labels: Record<JobStatus, string> = {
      queued: '排队中', running: '进行中', validating: '校验并写入',
      needs_review: '分析完成，待评审', failed: '分析失败', cancelled: '已取消', interrupted: '已中断',
    }
    for (const [status, label] of Object.entries(labels) as [JobStatus, string][]) expect(statusLabels[status]).toBe(label)
    // 需求与符合性状态原有的中文名不受影响。
    expect(statusLabels.unknown).toBe('待判断')
    expect(statusLabels.pending).toBe('待评审')
  })

  it('summarises a created job with its mode and model', () => {
    expect(formatAuditDetail('analysis_job_created', created({ mode: 'hybrid', model: 'fake-chat', retry_of_job_id: null }))).toBe('LLM + 规则安全网 · 模型 fake-chat')
    expect(formatAuditDetail('analysis_job_created', created({ mode: 'rules', model: null, retry_of_job_id: null }))).toBe('规则通道 · 无模型参与')
  })

  it('states that a job created after another one ended was the user\'s explicit choice, instead of an automatic fallback', () => {
    const detail = created({ mode: 'rules', model: null, retry_of_job_id: '8ad1df1a-1234-5678-abcd-000000000000' })
    expect(formatAuditDetail('analysis_job_created', detail)).toBe('规则通道 · 无模型参与 · 用户在任务 8AD1DF1A 结束后显式选择')
  })

  it('summarises a failed job with its error code and the units processed so far', () => {
    const detail = created({ mode: 'hybrid', error_code: 'llm_call_failed', error: '第 3 个单元调用失败：模型服务返回 500', units_done: 2, units_total: 5, llm_calls: 2 })
    expect(formatAuditDetail('analysis_job_failed', detail)).toBe('LLM + 规则安全网 · 模型调用失败 · 已处理 2 / 5 单元')
    // 规则任务没有单元；不认识的错误码原样显示，不编一个原因。
    expect(formatAuditDetail('analysis_job_failed', created({ mode: 'rules', error_code: 'embedding_unavailable', units_done: 0, units_total: 0, llm_calls: 0 }))).toBe('规则通道 · 向量计算失败')
    expect(formatAuditDetail('analysis_job_failed', created({ mode: 'llm', error_code: 'something_new', units_done: 0, units_total: 4 }))).toBe('仅 LLM · something_new · 已处理 0 / 4 单元')
  })

  it('summarises cancelled and interrupted jobs, and says that an interrupted job is not resumed', () => {
    expect(formatAuditDetail('analysis_job_cancelled', JSON.stringify({ job_id: 'j1', units_done: 1, units_total: 5, llm_calls: 1 }))).toBe('用户取消 · 已处理 1 / 5 单元')
    expect(formatAuditDetail('analysis_job_cancelled', JSON.stringify({ job_id: 'j1', units_done: 0, units_total: 0, llm_calls: 0 }))).toBe('用户取消')
    expect(formatAuditDetail('analysis_job_interrupted', JSON.stringify({ job_id: 'j1', reason: 'service_restarted' }))).toBe('服务重启时被中断、未自动续跑（可以重试）')
  })

  it('passes through job events it cannot parse', () => {
    expect(formatAuditDetail('analysis_job_created', 'not json')).toBe('not json')
    expect(formatAuditDetail('analysis_job_failed', '[]')).toBe('[]')
  })

  it('gives every audit action a Chinese name and marks the ones that did not go as planned', () => {
    expect(auditActionName('analysis_job_created')).toBe('分析任务已创建')
    expect(auditActionName('analysis_job_failed')).toBe('分析任务失败')
    expect(auditActionName('analysis_job_cancelled')).toBe('分析任务已取消')
    expect(auditActionName('analysis_job_interrupted')).toBe('分析任务已中断')
    expect(auditActionName('document_ingested')).toBe('文档完成结构化')
    expect(auditActionName('document_deleted')).toBe('文档已删除')
    expect(auditActionName('embedding_reindexed')).toBe('向量索引已重建')
    expect(auditActionName('extraction_run')).toBe('抽取运行')
    expect(auditActionName('requirement_updated')).toBe('需求评审已更新')
    expect(auditActionName('candidate_accepted')).toBe('候选已接受')
    expect(auditActionName('candidate_rejected')).toBe('候选已驳回')
    expect(auditActionName('candidate_edited')).toBe('候选已人工修改')
    expect(auditActionName('something_new')).toBe('需求评审已更新')
    for (const action of ['requirement_updated', 'analysis_job_failed', 'analysis_job_cancelled', 'analysis_job_interrupted']) expect(isAuditWarning(action), action).toBe(true)
    // 候选的接受、驳回、人工修改都是人作出的评审决定，在总览里同样用提醒色。
    for (const action of ['candidate_accepted', 'candidate_rejected', 'candidate_edited']) expect(isAuditWarning(action), action).toBe(true)
    for (const action of ['extraction_run', 'analysis_job_created', 'document_ingested']) expect(isAuditWarning(action), action).toBe(false)
  })
})

describe('candidate review audit events on the overview', () => {
  it('lists the fields a person changed without printing whole passages', () => {
    const detail = JSON.stringify({ normalized_text: ['旧表述', '新表述'], category: ['其他', '服务与质保'], mandatory: [false, true], parameters: [[], [{ name: '质保期', value: '36', unit: '个月', comparator: null, tolerance: null }]] })
    expect(formatAuditDetail('candidate_edited', detail)).toBe('已人工修改 4 项：规范化需求：已修改 · 需求分类：其他 → 服务与质保 · 强制义务：否 → 是 · 参数：0 项 → 1 项')
    expect(formatAuditDetail('candidate_edited', JSON.stringify({ risk_reason: ['a', 'b'] }))).toBe('已人工修改 1 项：风险理由：已修改')
  })

  it('says whether an accepted candidate had been rejected before and shows the optional note', () => {
    expect(formatAuditDetail('candidate_accepted', JSON.stringify({ from: 'pending', to: 'in_review', note: null }))).toBe('候选已接受，进入评审')
    expect(formatAuditDetail('candidate_accepted', JSON.stringify({ from: 'rejected', to: 'in_review', note: '  原文已澄清 ' }))).toBe('候选已接受，进入评审（此前被驳回） · 备注：原文已澄清')
  })

  it('always shows the reason a candidate was rejected', () => {
    expect(formatAuditDetail('candidate_rejected', JSON.stringify({ from: 'in_review', to: 'rejected', reason: '原文表述有歧义，需要澄清后再评审。' }))).toBe('候选已驳回 · 原因：原文表述有歧义，需要澄清后再评审。')
  })

  it('passes through details it cannot parse and reads a single text field from an audit', () => {
    for (const action of ['candidate_edited', 'candidate_accepted', 'candidate_rejected']) {
      expect(formatAuditDetail(action, 'not json')).toBe('not json')
      expect(formatAuditDetail(action, '[]')).toBe('[]')
    }
    expect(formatAuditDetail('candidate_edited', JSON.stringify({ category: '不是一对值' }))).toBe('已人工修改 1 项：需求分类：不是一对值')
    expect(auditDetailText(JSON.stringify({ reason: '原文表述有歧义' }), 'reason')).toBe('原文表述有歧义')
    expect(auditDetailText(JSON.stringify({ reason: '' }), 'reason')).toBeNull()
    expect(auditDetailText('not json', 'reason')).toBeNull()
  })
})
