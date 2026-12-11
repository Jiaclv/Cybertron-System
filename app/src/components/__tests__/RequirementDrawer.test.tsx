import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import type { CandidateParameter, Requirement, RequirementDetail, StandardRef } from '../../types'
import { RequirementDrawer, SourceBlocks } from '../RequirementDrawer'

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

// 只走渲染这一步，不跑副作用（读详情、读标签集都在 effect 里）。渲染里一旦抛错，整页都会空白：项目没有错误边界。
// 测试环境里 vite 的开发插件会给每个 JSX 元素写上 code-path="文件:行:列"（只在 vite serve 下生效，构建产物里没有）：按标记断言之前先去掉它。
const render = (item: Requirement) => renderToStaticMarkup(<RequirementDrawer item={item} position={{ index: 0, total: 1 }} onClose={() => undefined} onSaved={async () => undefined} onStep={() => undefined} onLocate={() => undefined} onFindSimilar={() => undefined} llmConfigured={false} llmError="" onNavigate={() => undefined} notify={() => undefined} />).replace(/ code-path="[^"]*"/g, '')

describe('RequirementDrawer 的"参数与标准"', () => {
  it('mounts the compliance panel between 检索相似需求 and the candidate actions, inside the scrolling part of the drawer', () => {
    // 面板与当前需求同屏：位置在"检索相似需求"之后、"候选操作"之前。渲染里不跑副作用，详情还没读回来：面板如实写"正在读取"。
    const html = render(requirement())
    const panel = html.indexOf('<section class="compliance-panel" aria-label="符合性建议">')
    expect(panel).toBeGreaterThan(html.indexOf('similar-button'))
    expect(panel).toBeLessThan(html.indexOf('candidate-actions'))
    expect(panel).toBeGreaterThan(html.indexOf('drawer-scroll'))
    expect(panel).toBeLessThan(html.indexOf('drawer-footer'))
    expect(html).toContain('正在读取符合性建议…')
    expect(html).not.toContain('compliance-card')
  })

  it('lists the parameters and the standard references of a candidate that has them', () => {
    const html = render(requirement())
    expect(html).toContain('短路阻抗：12 %（=）')
    expect(html).toContain('GB 1094.1-2013')
    expect(html).not.toContain('这条候选没有结构化参数或标准引用。')
    expect(html).not.toContain('数据无效')
  })

  it('says so when a candidate has neither', () => {
    const html = render(requirement({ parameters: [], standards: [] }))
    expect(html).toContain('这条候选没有结构化参数或标准引用。')
    expect(html).not.toContain('数据无效')
  })

  // 接口约定这两个字段是数组；直接改接口会让库里留下 null（复审时用同样的渲染方式复现过：读 .length 抛错）。
  it('keeps rendering a candidate whose lists came back as null and says the data is invalid instead of showing "no parameters"', () => {
    const nullParameters = render(requirement({ parameters: null as unknown as CandidateParameter[] }))
    expect(nullParameters).toContain('这条需求的参数数据无效')
    expect(nullParameters).not.toContain('这条候选没有结构化参数或标准引用。')
    expect(nullParameters).toContain('GB 1094.1-2013') // 没有坏的那一项照常显示
    const nullStandards = render(requirement({ standards: null as unknown as StandardRef[] }))
    expect(nullStandards).toContain('这条需求的标准引用数据无效')
    expect(nullStandards).toContain('短路阻抗：12 %（=）')
    expect(nullStandards).not.toContain('这条候选没有结构化参数或标准引用。')
    const both = render(requirement({ parameters: null as unknown as CandidateParameter[], standards: null as unknown as StandardRef[] }))
    expect(both).toContain('这条需求的参数、标准引用数据无效')
    expect(both).not.toContain('这条候选没有结构化参数或标准引用。')
  })
})

describe('RequirementDrawer 的来源块', () => {
  const loaded = { requirement: requirement(), audits: [], suggestion: null, compliance_suggestions: [], compliance_job: null, blocks: [{ id: 'blk-1', page: 3, idx: 0, kind: 'paragraph', text: '短路阻抗：12 %' }] } as RequirementDetail
  const plain = (html: string) => html.replace(/ code-path="[^"]*"/g, '').replace(/<svg[\s\S]*?<\/svg>/g, '<svg/>')
  const renderBlocks = (detail: RequirementDetail | null, loadError = '') => plain(renderToStaticMarkup(<SourceBlocks detail={detail} loadError={loadError} onRetry={() => undefined} />))

  it('lists the blocks once the detail is there, and reads as loading before it is', () => {
    expect(renderBlocks(loaded)).toContain('<section class="source-blocks"><div class="drawer-section-title"><span>来源块 · 1</span>')
    expect(renderBlocks(loaded)).toContain('<code>blk-1</code> · 第 3 页 · 段落<p>短路阻抗：12 %</p>')
    expect(renderBlocks(null)).toContain('正在加载来源块…')
    expect(renderBlocks(null)).not.toContain('重试')
  })

  // 复审第 5 条：详情读失败以前只是把详情设成 null，这一行于是一直写着"正在加载来源块"，没有原因也没有重试。
  it('gives the reason and a retry instead of reading as loading for ever when the detail could not be read', () => {
    const html = renderBlocks(null, '请求失败（500）')
    expect(html).toContain('<p class="loading-line"><svg/><span>需求详情读取失败：请求失败（500）</span><button class="text-button"><svg/> 重试</button></p>')
    expect(html).not.toContain('正在加载来源块…')
    // 详情已经读到了：重试之前留下的失败原因不再显示。
    const recovered = renderBlocks(loaded, '请求失败（500）')
    expect(recovered).toContain('来源块 · 1')
    expect(recovered).not.toContain('需求详情读取失败')
  })
})
