import { useMemo, useState } from 'react'
import { ChevronRight, Download, Filter, Search } from 'lucide-react'
import type { Requirement } from '../types'
import { shortId } from '../lib/format'
import { EmptyState, PageTitle, RiskBadge, StatusBadge } from './Ui'

interface Props {
  items: Requirement[]
  onSelect: (item: Requirement) => void
}

export function Requirements({ items, onSelect }: Props) {
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('')
  const [discipline, setDiscipline] = useState('')
  const disciplines = useMemo(() => [...new Set(items.map(item => item.discipline))], [items])
  const filtered = useMemo(() => items.filter(item => {
    const matchesQuery = !query || `${item.original_text}${item.document_name}`.toLowerCase().includes(query.toLowerCase())
    return matchesQuery && (!status || item.compliance_status === status) && (!discipline || item.discipline === discipline)
  }), [items, query, status, discipline])
  return <div className="view-stack">
    <PageTitle title="需求评审矩阵" description="规则先形成可枚举候选，责任人再确认符合性与承诺。点击任意需求查看原文证据并保存评审。" actions={<a className="button button-secondary" href="/api/export/requirements.csv" download><Download size={16} /> 导出 CSV</a>} />
    <div className="filter-bar">
      <label className="search-field"><Search size={17} /><span className="sr-only">筛选需求</span><input value={query} onChange={event => setQuery(event.target.value)} placeholder="搜索需求原文或来源文档" /></label>
      <label className="select-field"><Filter size={15} /><span className="sr-only">符合性状态</span><select value={status} onChange={event => setStatus(event.target.value)}><option value="">全部符合性</option><option value="unknown">待判断</option><option value="met">符合</option><option value="partial">部分符合</option><option value="gap">存在偏差</option></select></label>
      <label className="select-field"><span className="sr-only">专业</span><select value={discipline} onChange={event => setDiscipline(event.target.value)}><option value="">全部专业</option>{disciplines.map(value => <option key={value}>{value}</option>)}</select></label>
      <span className="filter-count">{filtered.length} / {items.length} 条</span>
    </div>
    <section className="requirement-table-wrap">
      {filtered.length === 0 ? <EmptyState title="没有匹配的需求" detail="调整关键词或筛选条件后重试。" action={<button className="button button-secondary" onClick={() => { setQuery(''); setStatus(''); setDiscipline('') }}>清除筛选</button>} /> : <table className="requirement-table">
        <thead><tr><th>需求 / 来源</th><th className="col-discipline">专业</th><th>风险</th><th>符合性</th><th className="col-workflow">评审状态</th><th><span className="sr-only">打开</span></th></tr></thead>
        <tbody>{filtered.map(item => <tr key={item.id}>
          <td><button className="requirement-cell" onClick={() => onSelect(item)}><span className="requirement-id">REQ-{shortId(item.id)} {item.mandatory && <b>强制</b>}</span><strong>{item.original_text}</strong><small>{item.document_name} · {item.source_locator}</small></button></td>
          <td className="col-discipline"><span className="discipline-tag">{item.discipline}</span><small className="table-subline">{item.category}</small></td>
          <td><RiskBadge value={item.risk} /></td>
          <td><StatusBadge value={item.compliance_status} /></td>
          <td className="col-workflow"><StatusBadge value={item.workflow_state} />{item.owner && <small className="table-subline">{item.owner}</small>}</td>
          <td><button className="icon-button" onClick={() => onSelect(item)} aria-label={`评审需求 ${shortId(item.id)}`}><ChevronRight size={18} /></button></td>
        </tr>)}</tbody>
      </table>}
    </section>
    <div className="table-note"><span>抽取方式：确定性规则候选 v1</span><span>符合性与评审状态必须由人工确认</span></div>
  </div>
}
