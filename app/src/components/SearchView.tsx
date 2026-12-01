import { useCallback, useEffect, useRef, useState } from 'react'
import { ArrowUpRight, Braces, FileSearch, LoaderCircle, Search, Sparkles } from 'lucide-react'
import { api } from '../lib/api'
import { shortId } from '../lib/format'
import type { Requirement, SearchResponse } from '../types'
import { EmptyState, InlineError, PageTitle, RiskBadge } from './Ui'

type Mode = 'hybrid' | 'lexical' | 'semantic'
const examples = ['消防联动要求', 'IP54 防护等级', '168 小时试运行']

export function SearchView({ initialQuery, onSelect }: { initialQuery: string; onSelect: (item: Requirement) => void }) {
  const [query, setQuery] = useState(initialQuery)
  const [mode, setMode] = useState<Mode>('hybrid')
  const [result, setResult] = useState<SearchResponse | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [elapsed, setElapsed] = useState<number | null>(null)
  const startedInitial = useRef(false)
  const run = useCallback(async (text: string, selectedMode: Mode) => {
    if (!text.trim()) { setError('请输入要检索的需求、标准号或参数。'); return }
    setBusy(true); setError('')
    const started = performance.now()
    try {
      const response = await api.search(text.trim(), selectedMode)
      setResult(response)
      setElapsed(Math.round(performance.now() - started))
    } catch (reason) { setError(reason instanceof Error ? reason.message : '检索失败'); setResult(null) } finally { setBusy(false) }
  }, [])
  useEffect(() => {
    if (!initialQuery || startedInitial.current) return
    startedInitial.current = true
    void run(initialQuery, 'hybrid')
  }, [initialQuery, run])
  return <div className="view-stack search-view">
    <PageTitle title="混合检索" description="关键词负责精确词项，向量负责可替换的语义召回，RRF 负责融合排序；每一路结果都可独立检查。" />
    <form className="search-console" onSubmit={event => { event.preventDefault(); void run(query, mode) }}>
      <label className="search-main-field"><Search size={21} /><span className="sr-only">检索需求</span><input value={query} onChange={event => setQuery(event.target.value)} placeholder="输入需求、标准号、参数或历史案例…" autoFocus={Boolean(initialQuery)} /><button className="button button-primary" disabled={busy} type="submit">{busy ? <LoaderCircle className="spin" size={17} /> : <FileSearch size={17} />} 检索</button></label>
      <div className="search-options"><div className="segmented" aria-label="检索模式">{([{ key: 'hybrid', label: '混合 RRF' }, { key: 'lexical', label: '仅关键词' }, { key: 'semantic', label: '仅向量' }] as { key: Mode; label: string }[]).map(item => <button type="button" key={item.key} className={mode === item.key ? 'active' : ''} onClick={() => { setMode(item.key); if (query.trim()) void run(query, item.key) }}>{item.label}</button>)}</div><span>RRF k = 60 · 最多返回 12 条</span></div>
    </form>
    <div className="example-queries"><span>试试</span>{examples.map(example => <button key={example} onClick={() => { setQuery(example); void run(example, mode) }}>{example}<ArrowUpRight size={13} /></button>)}</div>
    {error && <InlineError message={error} />}
    {result?.warning && <div className="warning-banner"><Braces size={18} /><span>{result.warning}</span></div>}
    {result && <div className="search-summary"><div><strong>“{result.query}”</strong><span> 返回 {result.items.length} 条结果{elapsed !== null && ` · 本次请求 ${elapsed} ms`}</span></div><span className={result.embedding.degraded ? 'degraded-label' : 'production-label'}>{result.embedding.degraded ? '本地联调向量' : result.embedding.model}</span></div>}
    {result && result.items.length === 0 ? <EmptyState title="没有找到匹配结果" detail="尝试缩短查询、切换关键词模式，或先导入包含相关内容的文档。" /> : <div className="search-results">
      {result?.items.map((hit, index) => <button className="search-result" key={hit.requirement.id} onClick={() => onSelect(hit.requirement)}>
        <span className="result-index">{String(index + 1).padStart(2, '0')}</span>
        <div className="result-content"><div className="result-meta"><span>REQ-{shortId(hit.requirement.id)}</span><span>{hit.requirement.discipline}</span><RiskBadge value={hit.requirement.risk} /></div><strong>{hit.requirement.original_text}</strong><p>{hit.requirement.document_name} · {hit.requirement.source_locator}</p><div className="rank-pills"><span>{hit.match_mode}匹配</span>{hit.lexical_rank && <span>关键词 #{hit.lexical_rank}</span>}{hit.semantic_rank && <span>向量 #{hit.semantic_rank}</span>}<span>排序分 {hit.score.toFixed(4)}</span></div></div>
        <ArrowUpRight className="result-arrow" size={20} />
      </button>)}
    </div>}
    {!result && !busy && <div className="search-explainer"><Sparkles size={22} /><div><strong>排序分不是正确率</strong><p>当前分数仅用于同一查询内排序。本地哈希向量只是可离线运行的适配器验证，后续接入真实 Embedding API 后才适合评估语义检索质量。</p></div></div>}
  </div>
}
