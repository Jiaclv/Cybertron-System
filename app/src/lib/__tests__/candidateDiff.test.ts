import { describe, expect, it } from 'vitest'
import type { AnalysisDiffItem, CandidateParameter, DiffCandidate, DiffSummary, Requirement, StandardRef } from '../../types'
import { CHANGE_LABELS, DIFF_KIND_LABELS, candidateChanges, candidateFormOf, comparableRunIds, diffHeadline, formatChange, formatParameter, groupDiff } from '../candidateDiff'

function requirement(overrides: Partial<Requirement> = {}): Requirement {
  return {
    id: 'r1', document_id: 'd1', document_name: '规范书.txt', source_locator: '第 1 页 · 块 3',
    original_text: '短路阻抗：12 %，应符合 GB 1094.1-2013 的要求。', normalized_text: '短路阻抗应为 12 %。', category: '性能参数', discipline: '电磁与损耗',
    mandatory: true, risk: 'low', compliance_status: 'unknown', workflow_state: 'pending', owner: '', review_note: '', revision: 1,
    extraction_method: 'x', page: 1, block_ids: ['b3'], source: 'llm', needs_review: false, review_reason: null,
    modality: '应', risk_type: '性能与成本', risk_reason: '数值偏差影响并列运行', confidence: null, model: 'm', prompt_version: 'extract-v2',
    parameters: [{ name: '短路阻抗', value: '12', unit: '%', comparator: '=', tolerance: null }], standards: [{ code: 'GB 1094.1-2013' }],
    uncertainty_reason: null, human_edited: false,
    ...overrides,
  }
}

const impedance: CandidateParameter = { name: '短路阻抗', value: '12', unit: '%', comparator: '=', tolerance: null }

describe('candidateChanges', () => {
  it('returns null when nothing in the form differs from the requirement', () => {
    const item = requirement()
    expect(candidateChanges(item, candidateFormOf(item))).toBeNull()
  })

  it('only carries the fields that really changed', () => {
    const item = requirement()
    const form = { ...candidateFormOf(item), normalized_text: '短路阻抗应为 12 %，按 GB 1094.1 执行。', category: '标准与认证' }
    expect(candidateChanges(item, form)).toEqual({ normalized_text: '短路阻抗应为 12 %，按 GB 1094.1 执行。', category: '标准与认证' })
    expect(candidateChanges(item, { ...candidateFormOf(item), discipline: '绝缘与试验', risk: 'medium', risk_type: '合规与认证' })).toEqual({ discipline: '绝缘与试验', risk: 'medium', risk_type: '合规与认证' })
  })

  it('ignores surrounding whitespace in the normalised text instead of saving it as a change', () => {
    const item = requirement()
    expect(candidateChanges(item, { ...candidateFormOf(item), normalized_text: `  ${item.normalized_text}\n` })).toBeNull()
  })

  it('treats an empty string and null as the same optional text', () => {
    const item = requirement({ modality: null, risk_reason: null })
    expect(candidateChanges(item, { ...candidateFormOf(item), modality: '  ', risk_reason: '' })).toBeNull()
    expect(candidateChanges(item, { ...candidateFormOf(item), risk_reason: '  ' })).toBeNull()
    expect(candidateChanges(item, { ...candidateFormOf(item), risk_reason: '数值影响温升' })).toEqual({ risk_reason: '数值影响温升' })
    expect(candidateChanges(requirement(), { ...candidateFormOf(requirement()), risk_reason: '   ' })).toEqual({ risk_reason: null })
  })

  it('clears the modality together with the mandatory flag, because the field cannot be filled in when not mandatory', () => {
    const item = requirement({ mandatory: true, modality: '应' })
    expect(candidateChanges(item, { ...candidateFormOf(item), mandatory: false, modality: '应' })).toEqual({ mandatory: false, modality: null })
    // 本来就不强制的需求：强制表达保持原样，不因为表单里这一项不可填而被清掉。
    const loose = requirement({ mandatory: false, modality: null })
    expect(candidateChanges(loose, { ...candidateFormOf(loose), mandatory: false, modality: '' })).toBeNull()
  })

  it('compares parameters and standards by content, not by key order or object identity', () => {
    const item = requirement()
    const reordered: CandidateParameter = { comparator: '=', tolerance: null, unit: '%', value: '12', name: '短路阻抗' }
    expect(candidateChanges(item, { ...candidateFormOf(item), parameters: [reordered] })).toBeNull()
    const added: StandardRef = { code: 'IEC 60076-3' }
    expect(candidateChanges(item, { ...candidateFormOf(item), standards: [...item.standards, added] })).toEqual({ standards: [...item.standards, added] })
    expect(candidateChanges(item, { ...candidateFormOf(item), parameters: [] })).toEqual({ parameters: [] })
  })
})

describe('formatChange', () => {
  it('summarises long text as modified instead of printing whole passages', () => {
    expect(formatChange('normalized_text', ['旧表述', '新表述'])).toBe('已修改')
    expect(formatChange('risk_reason', ['理由一', '理由二'])).toBe('已修改')
  })

  it('writes the mandatory flag as 否 / 是 and lists as item counts', () => {
    expect(formatChange('mandatory', [false, true])).toBe('否 → 是')
    expect(formatChange('mandatory', [true, false])).toBe('是 → 否')
    expect(formatChange('parameters', [[], [impedance, impedance]])).toBe('0 项 → 2 项')
    expect(formatChange('standards', [[{ code: 'a' }, { code: 'b' }], []])).toBe('2 项 → 0 项')
  })

  it('writes old → new for label fields, with risk levels and missing values in Chinese', () => {
    expect(formatChange('category', ['性能参数', '标准与认证'])).toBe('性能参数 → 标准与认证')
    expect(formatChange('risk', ['low', 'medium'])).toBe('一般 → 需关注')
    expect(formatChange('risk_type', [null, '合规与认证'])).toBe('— → 合规与认证')
    expect(formatChange('modality', ['应', '必须'])).toBe('应 → 必须')
    expect(CHANGE_LABELS.risk).toBe('风险等级')
  })
})

describe('formatParameter', () => {
  it('writes name, value and unit, with comparator and tolerance in brackets when present', () => {
    expect(formatParameter(impedance)).toBe('短路阻抗：12 %（=）')
    expect(formatParameter({ name: '短路阻抗', value: '12', unit: '%', comparator: '=', tolerance: '± 5 %' })).toBe('短路阻抗：12 %（= · ± 5 %）')
    expect(formatParameter({ name: '质保期', value: '36', unit: null, comparator: null, tolerance: '± 2' })).toBe('质保期：36（± 2）')
    expect(formatParameter({ name: '台数', value: '3', unit: null, comparator: null, tolerance: null })).toBe('台数：3')
  })

  it('shows the code "range" in Chinese and keeps the six symbols as they are', () => {
    expect(formatParameter({ name: '环境温度', value: '-5~45', unit: '℃', comparator: 'range', tolerance: null })).toBe('环境温度：-5~45 ℃（范围）')
    expect(formatParameter({ name: '空载损耗', value: '95', unit: 'kW', comparator: '<=', tolerance: null })).toBe('空载损耗：95 kW（<=）')
  })
})

function candidate(id: string, text: string, overrides: Partial<DiffCandidate> = {}): DiffCandidate {
  return {
    suggestion_id: id, run_id: 'run1', source: 'llm', block_ids: ['b1'], quote: text, requirement_text: text, mandatory: true, modality: '应',
    category: '性能参数', discipline: '电磁与损耗', risk: 'low', risk_type: '无', model: 'fake', parameters: [], standards: [], ...overrides,
  }
}

function item(kind: AnalysisDiffItem['kind'], id: string, text: string, overrides: Partial<AnalysisDiffItem> = {}): AnalysisDiffItem {
  return {
    kind, base: kind === 'added' ? null : candidate(id, text), target: kind === 'removed' ? null : candidate(id, text), changes: {}, requirement: null,
    approved_missing: false, ...overrides,
  }
}

describe('groupDiff', () => {
  it('groups by kind in display order, keeps the write order inside a group and leaves empty groups out', () => {
    const groups = groupDiff([
      item('reworded', 's1', '甲'), item('added', 's2', '乙'), item('modified', 's3', '丙'), item('added', 's4', '丁'), item('removed', 's5', '戊'),
    ])
    expect(groups.map(group => [group.kind, group.label, group.items.map(entry => entry.target?.suggestion_id ?? entry.base?.suggestion_id)])).toEqual([
      ['added', '新增', ['s2', 's4']], ['removed', '移除', ['s5']], ['modified', '标签变化', ['s3']], ['reworded', '仅表述变化', ['s1']],
    ])
    expect(Object.keys(DIFF_KIND_LABELS)).toEqual(['added', 'removed', 'modified', 'reworded'])
  })

  it('returns no groups when both runs produced the same candidates', () => {
    expect(groupDiff([])).toEqual([])
  })
})

describe('diffHeadline', () => {
  const summary = (overrides: Partial<DiffSummary>): DiffSummary => ({ added: 0, removed: 0, modified: 0, reworded: 0, unchanged: 0, ...overrides })

  it('lists the changed kinds with their counts and only counts the unchanged ones', () => {
    expect(diffHeadline(summary({ added: 1, removed: 1, modified: 1, reworded: 1, unchanged: 1 }))).toBe('新增 1 · 移除 1 · 标签变化 1 · 仅表述变化 1（另有 1 条未变）')
  })

  it('leaves out kinds at zero and says so when nothing changed', () => {
    expect(diffHeadline(summary({ added: 2, unchanged: 3 }))).toBe('新增 2（另有 3 条未变）')
    expect(diffHeadline(summary({ unchanged: 5 }))).toBe('没有差异（另有 5 条未变）')
    expect(diffHeadline(summary({}))).toBe('没有差异')
  })
})

describe('comparableRunIds', () => {
  // runs 按接口的顺序：新的在前。
  const run = (id: string, status: 'completed' | 'failed' = 'completed') => ({ id, status })

  it('names the two newest completed runs: the newer one is the target, the one before it is the baseline', () => {
    expect(comparableRunIds([run('r3'), run('r2'), run('r1')])).toEqual({ target_run_id: 'r3', base_run_id: 'r2' })
    expect(comparableRunIds([run('r2'), run('r1')])).toEqual({ target_run_id: 'r2', base_run_id: 'r1' })
  })

  it('leaves failed runs out, also when the newest run is a failed one', () => {
    expect(comparableRunIds([run('r4', 'failed'), run('r3'), run('r2', 'failed'), run('r1')])).toEqual({ target_run_id: 'r3', base_run_id: 'r1' })
    expect(comparableRunIds([run('r3', 'failed'), run('r2'), run('r1')])).toEqual({ target_run_id: 'r2', base_run_id: 'r1' })
  })

  it('returns null with fewer than two completed runs', () => {
    expect(comparableRunIds([])).toBeNull()
    expect(comparableRunIds([run('r2')])).toBeNull()
    expect(comparableRunIds([run('r2', 'failed'), run('r1')])).toBeNull()
    expect(comparableRunIds([run('r2', 'failed'), run('r1', 'failed')])).toBeNull()
  })
})
