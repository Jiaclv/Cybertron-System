import { describe, expect, it } from 'vitest'
import type { ExtractionRun, RunStats } from '../../types'
import { formatAuditDetail, shortId } from '../format'
import { coveragePercent, flaggedCandidates, formatCoverage, totalTokens } from '../runStats'

function run(stats: Partial<RunStats>, llmConfigured = true): ExtractionRun {
  return {
    id: 'run1', document_id: 'd1', mode: 'hybrid', status: 'completed', llm_configured: llmConfigured, model: 'fake', prompt_version: 'extract-v1',
    parser_version: 'docmodel-v1', taxonomy_version: 't1', error: null, created_at: '2026-12-01T00:00:00Z',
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
