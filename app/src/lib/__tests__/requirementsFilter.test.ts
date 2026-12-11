import { describe, expect, it } from 'vitest'
import type { Requirement } from '../../types'
import { PAGE_SIZE, filterRequirements, paginate, positionOf, reviewQueue, stepRequirement } from '../requirementsFilter'

function requirement(index: number, overrides: Partial<Requirement> = {}): Requirement {
  return {
    id: `r${index}`, document_id: 'd1', document_name: `规范书-${index % 3}.txt`, source_locator: `第 1 页 · 块 ${index}`,
    original_text: `原文 ${index} 应满足要求`, normalized_text: `规范化 ${index}`, category: '性能参数', discipline: index % 2 ? '电磁与损耗' : '绝缘与试验',
    mandatory: true, risk: 'low', compliance_status: index % 2 ? 'unknown' : 'met', workflow_state: 'pending', owner: '', review_note: '', revision: 1,
    extraction_method: 'x', page: 1, block_ids: [`b${index}`], source: index % 3 ? 'rules' : 'llm', needs_review: index % 4 === 0, review_reason: null,
    modality: null, risk_type: null, risk_reason: null, confidence: null, model: null, prompt_version: null,
    parameters: [], standards: [], uncertainty_reason: null, human_edited: false,
    ...overrides,
  }
}

const none = { query: '', status: '', discipline: '', source: '', onlyFlagged: false } as const

describe('filterRequirements', () => {
  const items = [requirement(0), requirement(1), requirement(2)]

  it('passes everything through when no filter is set', () => {
    expect(filterRequirements(items, none)).toEqual(items)
  })

  it('hides rejected candidates by default and lists them when includeRejected is set', () => {
    const mixed = [requirement(0, { workflow_state: 'rejected' }), requirement(1), requirement(2, { workflow_state: 'approved' })]
    expect(filterRequirements(mixed, none).map(item => item.id)).toEqual(['r1', 'r2'])
    expect(filterRequirements(mixed, { ...none, includeRejected: false }).map(item => item.id)).toEqual(['r1', 'r2'])
    expect(filterRequirements(mixed, { ...none, includeRejected: true })).toEqual(mixed)
    // "显示已驳回"与其余条件是与的关系：勾了之后，别的筛选照常生效（r0 是 LLM 来源，r1 是规则来源）。
    expect(filterRequirements(mixed, { ...none, source: 'llm' })).toEqual([])
    expect(filterRequirements(mixed, { ...none, includeRejected: true, source: 'llm' }).map(item => item.id)).toEqual(['r0'])
  })

  it('matches the query case-insensitively against original text, normalized text and document name', () => {
    expect(filterRequirements(items, { ...none, query: ' 规范化 1 ' }).map(item => item.id)).toEqual(['r1'])
    expect(filterRequirements(items, { ...none, query: '规范书-2' }).map(item => item.id)).toEqual(['r2'])
    expect(filterRequirements(items, { ...none, query: '原文' })).toHaveLength(3)
    expect(filterRequirements(items, { ...none, query: '不存在' })).toEqual([])
  })

  it('combines status, discipline, source and review flag with AND semantics', () => {
    expect(filterRequirements(items, { ...none, status: 'met' }).map(item => item.id)).toEqual(['r0', 'r2'])
    expect(filterRequirements(items, { ...none, source: 'llm' }).map(item => item.id)).toEqual(['r0'])
    expect(filterRequirements(items, { ...none, onlyFlagged: true }).map(item => item.id)).toEqual(['r0'])
    expect(filterRequirements(items, { ...none, discipline: '电磁与损耗' }).map(item => item.id)).toEqual(['r1'])
    expect(filterRequirements(items, { ...none, status: 'met', source: 'rules' }).map(item => item.id)).toEqual(['r2'])
    expect(filterRequirements(items, { ...none, status: 'unknown', source: 'llm' })).toEqual([])
  })
})

describe('reviewQueue', () => {
  it('keeps only high-risk candidates that were not rejected', () => {
    const items = [
      requirement(0, { risk: 'high' }), requirement(1, { risk: 'low' }), requirement(2, { risk: 'high' }),
      requirement(3, { risk: 'high', workflow_state: 'rejected' }), requirement(4, { risk: 'high', workflow_state: 'in_review' }),
    ]
    expect(reviewQueue(items).map(item => item.id)).toEqual(['r0', 'r2', 'r4'])
    expect(reviewQueue([])).toEqual([])
  })
})

describe('paginate', () => {
  it('returns an empty first page for an empty list', () => {
    expect(paginate([], 3)).toEqual({ rows: [], page: 1, pages: 1, total: 0, start: 0, end: 0 })
  })

  it('splits by page size and reports human-friendly ranges', () => {
    const items = Array.from({ length: PAGE_SIZE + 7 }, (_, index) => index)
    const last = paginate(items, 2)
    expect(last).toMatchObject({ page: 2, pages: 2, total: PAGE_SIZE + 7, start: PAGE_SIZE, end: PAGE_SIZE + 7 })
    expect(last.rows).toHaveLength(7)
  })

  it('clamps out-of-range and invalid page numbers instead of returning nothing', () => {
    const items = Array.from({ length: 120 }, (_, index) => index)
    expect(paginate(items, 99).page).toBe(3)
    expect(paginate(items, 0).page).toBe(1)
    expect(paginate(items, -4).page).toBe(1)
    expect(paginate(items, Number.NaN).page).toBe(1)
    expect(paginate(items, 2.7).page).toBe(2)
  })
})

describe('review navigation', () => {
  const items = [requirement(0), requirement(1), requirement(2)]

  it('reports the position of the current requirement', () => {
    expect(positionOf(items, 'r1')).toEqual({ index: 1, total: 3 })
    expect(positionOf(items, 'missing')).toEqual({ index: 0, total: 3 })
    expect(positionOf([], 'r1')).toEqual({ index: 0, total: 0 })
  })

  it('moves one step and stops at the ends', () => {
    expect(stepRequirement(items, 'r0', 1)?.id).toBe('r1')
    expect(stepRequirement(items, 'r2', 1)?.id).toBe('r2')
    expect(stepRequirement(items, 'r0', -1)?.id).toBe('r0')
    expect(stepRequirement(items, 'r2', -1)?.id).toBe('r1')
  })

  it('falls back to the first requirement or null when the current one is unknown', () => {
    expect(stepRequirement(items, 'gone', 1)?.id).toBe('r0')
    expect(stepRequirement([], 'r0', 1)).toBeNull()
  })
})
