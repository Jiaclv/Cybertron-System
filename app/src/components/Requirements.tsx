import { useMemo, useState } from 'react'
import { Ban, ChevronLeft, ChevronRight, Download, Filter, Search, TriangleAlert } from 'lucide-react'
import type { Requirement } from '../types'
import { shortId } from '../lib/format'
import { filterRequirements, paginate, type RequirementFilters } from '../lib/requirementsFilter'
import { EmptyState, PageTitle, RiskBadge, StatusBadge } from './Ui'

interface Props {
  items: Requirement[]
  onSelect: (item: Requirement) => void
}

// 已驳回的候选默认不列出来：驳回是评审员已经作出的决定，要在矩阵里看它们得勾"显示已驳回"。
const EMPTY_FILTERS: RequirementFilters = { query: '', status: '', discipline: '', source: '', onlyFlagged: false, includeRejected: false }

export function Requirements({ items, onSelect }: Props) {
  const [filters, setFilters] = useState<RequirementFilters>(EMPTY_FILTERS)
  const [page, setPage] = useState(1)
  const disciplines = useMemo(() => [...new Set(items.map(item => item.discipline))], [items])
  const flagged = items.filter(item => item.needs_review).length
  const rejected = items.filter(item => item.workflow_state === 'rejected').length
  const llmCount = items.filter(item => item.source === 'llm').length
  const filtered = useMemo(() => filterRequirements(items, filters), [items, filters])
  const shown = useMemo(() => paginate(filtered, page), [filtered, page])
  const update = (patch: Partial<RequirementFilters>) => { setFilters(current => ({ ...current, ...patch })); setPage(1) }
  const reset = () => { setFilters(EMPTY_FILTERS); setPage(1) }
  return <div className="view-stack">
    <PageTitle title="需求评审矩阵" description="LLM 建议经校验门后进入矩阵，规则命中而 LLM 未覆盖的片段标记为需复核；符合性与承诺仍由人确认。" actions={<a className="button button-secondary" href="/api/export/requirements.csv" download><Download size={16} /> 导出 CSV</a>} />
    <div className="filter-bar">
      <label className="search-field"><Search size={17} /><span className="sr-only">筛选需求</span><input value={filters.query} onChange={event => update({ query: event.target.value })} placeholder="搜索需求原文、规范化需求或来源文档" /></label>
      <label className="select-field"><Filter size={15} /><span className="sr-only">符合性状态</span><select value={filters.status} onChange={event => update({ status: event.target.value })}><option value="">全部符合性</option><option value="unknown">待判断</option><option value="met">符合</option><option value="partial">部分符合</option><option value="gap">存在偏差</option></select></label>
      <label className="select-field"><span className="sr-only">专业</span><select value={filters.discipline} onChange={event => update({ discipline: event.target.value })}><option value="">全部专业</option>{disciplines.map(value => <option key={value}>{value}</option>)}</select></label>
      <label className="select-field"><span className="sr-only">抽取来源</span><select value={filters.source} onChange={event => update({ source: event.target.value as RequirementFilters['source'] })}><option value="">全部来源</option><option value="llm">LLM 建议（{llmCount}）</option><option value="rules">规则通道（{items.length - llmCount}）</option></select></label>
      <label className="checkbox-field"><input type="checkbox" checked={filters.onlyFlagged} onChange={event => update({ onlyFlagged: event.target.checked })} /><TriangleAlert size={14} /> 仅看需复核 <span className="count-label">{flagged}</span></label>
      <label className="checkbox-field"><input type="checkbox" checked={Boolean(filters.includeRejected)} onChange={event => update({ includeRejected: event.target.checked })} /><Ban size={14} /> 显示已驳回 <span className="count-label">{rejected}</span></label>
      <span className="filter-count">{filtered.length} / {items.length} 条</span>
    </div>
    <section className="requirement-table-wrap">
      {shown.rows.length === 0 ? <EmptyState title="没有匹配的需求" detail="调整关键词或筛选条件后重试。" action={<button className="button button-secondary" onClick={reset}>清除筛选</button>} /> : <table className="requirement-table">
        <thead><tr><th>需求 / 来源</th><th className="col-discipline">专业</th><th>风险</th><th>符合性</th><th className="col-workflow">评审状态</th><th><span className="sr-only">打开</span></th></tr></thead>
        <tbody>{shown.rows.map(item => {
          const restated = item.normalized_text && item.normalized_text !== item.original_text
          return <tr key={item.id} className={item.needs_review ? 'row-flagged' : undefined}>
            <td><button className="requirement-cell" onClick={() => onSelect(item)}>
              <span className="requirement-id">REQ-{shortId(item.id)} {item.mandatory && <b>强制</b>}<span className={`source-tag ${item.source}`}>{item.source === 'llm' ? 'LLM' : '规则'}</span>{item.needs_review && <span className="review-tag">需复核</span>}{item.human_edited && <span className="edited-tag">已人工修改</span>}</span>
              <strong>{restated ? item.normalized_text : item.original_text}</strong>
              {restated && <small>原文：{item.original_text}</small>}
              <small>{item.document_name} · {item.source_locator}{item.model ? ` · ${item.model}` : ''}</small>
            </button></td>
            <td className="col-discipline"><span className="discipline-tag">{item.discipline}</span><small className="table-subline">{item.category}{item.risk_type && item.risk_type !== '无' ? ` · ${item.risk_type}` : ''}</small></td>
            <td><RiskBadge value={item.risk} /></td>
            <td><StatusBadge value={item.compliance_status} /></td>
            <td className="col-workflow"><StatusBadge value={item.workflow_state} />{item.owner && <small className="table-subline">{item.owner}</small>}</td>
            <td><button className="icon-button" onClick={() => onSelect(item)} aria-label={`评审需求 ${shortId(item.id)}`}><ChevronRight size={18} /></button></td>
          </tr> })}</tbody>
      </table>}
    </section>
    {shown.pages > 1 && <nav className="pager" aria-label="分页">
      <span>第 {shown.page} / {shown.pages} 页 · 本页 {shown.start + 1}–{shown.end} 条，共 {shown.total} 条</span>
      <button className="button button-quiet" onClick={() => setPage(shown.page - 1)} disabled={shown.page <= 1} aria-label="上一页"><ChevronLeft size={15} /> 上一页</button>
      <button className="button button-quiet" onClick={() => setPage(shown.page + 1)} disabled={shown.page >= shown.pages} aria-label="下一页">下一页 <ChevronRight size={15} /></button>
    </nav>}
    <div className="table-note"><span>抽取来源：规则通道 {items.length - llmCount} 条 · LLM 建议 {llmCount} 条（校验门 A/B 已通过）</span><span>符合性与评审状态必须由人工确认</span></div>
  </div>
}
