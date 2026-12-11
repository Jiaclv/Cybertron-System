import { useCallback, useEffect, useRef, useState } from 'react'
import { ArrowUpRight, Braces, FileSearch, LoaderCircle, Search, Sparkles, X } from 'lucide-react'
import { pollJob } from '../hooks/useJob'
import { api } from '../lib/api'
import { explainWithoutModel, mergeRerank, rerankResultOf, RERANK_STATUS_LABELS } from '../lib/compliance'
import { shortId } from '../lib/format'
import { isTerminal, jobErrorHint } from '../lib/jobStatus'
import type { AnalysisJob, Requirement, RerankedHit, SearchResponse, ViewKey } from '../types'
import { EmptyState, InlineError, PageTitle, RiskBadge } from './Ui'

type Mode = 'hybrid' | 'lexical' | 'semantic'
const examples = ['消防联动要求', 'IP54 防护等级', '168 小时试运行']
const failureText = (reason: unknown, fallback: string) => (reason instanceof Error ? reason.message : fallback)

/** 检索页发起的 LLM 重排任务：id 一拿到就开始轮询；job 是最近一次读到的任务对象（第一次读回来之前是 null）。 */
interface RerankState {
  id: string
  job: AnalysisJob | null
  /** 最近一次读任务失败的原因；读成功之后清空。 */
  error: string
}

interface Props {
  initialQuery: string
  onSelect: (item: Requirement) => void
  llmConfigured: boolean
  /** 模型配置写错时后端给出的原因；未配置时是空串。 */
  llmError: string
  onNavigate: (view: ViewKey) => void
  notify: (message: string) => void
}

export function SearchView({ initialQuery, onSelect, llmConfigured, llmError, onNavigate, notify }: Props) {
  const [query, setQuery] = useState(initialQuery)
  const [mode, setMode] = useState<Mode>('hybrid')
  const [result, setResult] = useState<SearchResponse | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [elapsed, setElapsed] = useState<number | null>(null)
  // 当前这次检索的 LLM 重排任务；重新检索就丢掉上一次的（重排结果只对发起它的那批结果有效）。
  const [rerank, setRerank] = useState<RerankState | null>(null)
  const [rerankBusy, setRerankBusy] = useState(false)
  const startedInitial = useRef(false)
  const run = useCallback(async (text: string, selectedMode: Mode) => {
    if (!text.trim()) { setError('请输入要检索的需求、标准号或参数。'); return }
    setBusy(true); setError(''); setRerank(null)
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
  // 重排任务还在进行就每 1.5 秒读一次；到终态或卸载时停下。请求失败不算终态，记下错误照常轮询。
  const rerankId = rerank?.id ?? null
  useEffect(() => {
    if (!rerankId) return
    return pollJob(() => api.job(rerankId), {
      onUpdate: job => setRerank({ id: rerankId, job, error: '' }),
      onError: message => setRerank(current => (current && current.id === rerankId ? { ...current, error: message } : current)),
      onFinished: job => setRerank({ id: rerankId, job, error: '' }),
    })
  }, [rerankId])
  const rerankJob = rerank?.job ?? null
  const rerankRunning = rerank !== null && (rerankJob === null || !isTerminal(rerankJob.status))
  const rerankDone = rerankJob?.status === 'needs_review' ? rerankResultOf(rerankJob) : null
  const rerankApplied = rerankDone?.rerank_status === 'applied'
  // 重排已应用：按重排名次排，入榜的每条带适用性说明；被拒收、没有启用或者任务没走完时保持原来的顺序。
  const hits: RerankedHit[] = result ? (rerankApplied && rerankDone ? mergeRerank(result.items, rerankDone) : result.items) : []
  const rerankSearch = async () => {
    if (!result) return
    if (!llmConfigured) {
      // 未配置或配置写错时不发请求（后端对需要模型的重排直接拒绝）：提示后带人去"模块与接入"。检索页不是模态对话框，没有要关的东西。
      explainWithoutModel(llmError, '使用 LLM 重排', { notify, close: () => undefined, navigate: onNavigate })
      return
    }
    setRerankBusy(true); setError('')
    const started = performance.now()
    try {
      const response = await api.searchWithRerank(result.query, result.mode)
      // 接口先返回未重排的结果（与一次普通检索相同）：照常渲染，重排在后台做，结束后再调顺序。
      setResult({ items: response.items, query: response.query, mode: response.mode, warning: response.warning, embedding: response.embedding })
      setElapsed(Math.round(performance.now() - started))
      setRerank({ id: response.job_id, job: null, error: '' })
    } catch (reason) { setError(failureText(reason, 'LLM 重排失败')) } finally { setRerankBusy(false) }
  }
  const cancelRerank = async () => {
    if (!rerank) return
    setRerankBusy(true); setError('')
    try {
      setRerank({ id: rerank.id, job: await api.cancelJob(rerank.id), error: '' })
    } catch (reason) {
      // 多半是任务刚好结束、后端返回 409：轮询会把它刷新成真实状态。
      setError(failureText(reason, '取消重排失败'))
    } finally { setRerankBusy(false) }
  }
  const rerankEndedBadly = rerankJob?.status === 'failed' || rerankJob?.status === 'interrupted'
  return <div className="view-stack search-view">
    <PageTitle title="混合检索" description="关键词负责精确词项，向量负责可替换的语义召回，RRF 负责融合排序；每一路结果都可独立检查。" />
    <form className="search-console" onSubmit={event => { event.preventDefault(); void run(query, mode) }}>
      <label className="search-main-field"><Search size={21} /><span className="sr-only">检索需求</span><input value={query} onChange={event => setQuery(event.target.value)} placeholder="输入需求、标准号、参数或历史案例…" autoFocus={Boolean(initialQuery)} /><button className="button button-primary" disabled={busy} type="submit">{busy ? <LoaderCircle className="spin" size={17} /> : <FileSearch size={17} />} 检索</button></label>
      <div className="search-options"><div className="segmented" aria-label="检索模式">{([{ key: 'hybrid', label: '混合 RRF' }, { key: 'lexical', label: '仅关键词' }, { key: 'semantic', label: '仅向量' }] as { key: Mode; label: string }[]).map(item => <button type="button" key={item.key} className={mode === item.key ? 'active' : ''} onClick={() => { setMode(item.key); if (query.trim()) void run(query, item.key) }}>{item.label}</button>)}</div><div className="search-rerank"><button type="button" className="button button-secondary" disabled={busy || rerankBusy || rerankRunning || !result} onClick={() => { void rerankSearch() }}><Sparkles size={15} /> LLM 重排</button><span>RRF k = 60 · 最多返回 12 条</span></div></div>
    </form>
    <div className="example-queries"><span>试试</span>{examples.map(example => <button key={example} onClick={() => { setQuery(example); void run(example, mode) }}>{example}<ArrowUpRight size={13} /></button>)}</div>
    {error && <InlineError message={error} />}
    {result?.warning && <div className="warning-banner"><Braces size={18} /><span>{result.warning}</span></div>}
    {result && <div className="search-summary"><div><strong>“{result.query}”</strong><span> 返回 {hits.length} 条结果{elapsed !== null && ` · 本次请求 ${elapsed} ms`}</span></div><span className={result.embedding.degraded ? 'degraded-label' : 'production-label'}>{result.embedding.degraded ? '本地联调向量' : result.embedding.model}</span></div>}
    {/* LLM 重排：只显示任务的真实状态（进行中、已应用、被拒收、失败、取消），没有百分比进度。 */}
    {rerank && <div className="rerank-status-area">
      {rerankRunning && <p className="rerank-status" role="status"><LoaderCircle className="spin" size={14} /> LLM 重排中…</p>}
      {!rerankRunning && rerankApplied && <p className="rerank-status" role="status"><Sparkles size={14} /> {RERANK_STATUS_LABELS.applied}</p>}
      {rerankJob?.status === 'cancelled' && <p className="rerank-status" role="status">LLM 重排已取消，结果保持原排序。</p>}
      {rerankDone?.rerank_status === 'skipped' && <p className="rerank-status" role="status">{RERANK_STATUS_LABELS.skipped}，结果保持原排序。</p>}
      {rerankRunning && (rerankJob?.cancel_requested
        ? <button className="button button-secondary" disabled>正在取消</button>
        : <button className="button button-secondary" onClick={() => { void cancelRerank() }} disabled={rerankBusy}><X size={15} /> 取消重排</button>)}
      {rerank.error && <InlineError message={`读取重排任务状态失败：${rerank.error}（会继续重试）`} />}
      {rerankDone?.rerank_status === 'rejected' && <div className="warning-banner"><Braces size={18} /><span>LLM 重排的结果没有通过校验：{rerankDone.rerank_error || '未说明原因'}；已保留原排序</span></div>}
      {/* 任务结束却读不出结果：不猜，如实说明顺序没有变。 */}
      {rerankJob?.status === 'needs_review' && !rerankDone && <InlineError message="重排任务已经结束，但结果无法识别；已保留原排序。" />}
      {rerankEndedBadly && rerankJob && <InlineError message={`LLM 重排${rerankJob.status === 'failed' ? '失败' : '已中断'}：${rerankJob.error || jobErrorHint(rerankJob.error_code) || '原因未说明'}`} />}
    </div>}
    {result && hits.length === 0 ? <EmptyState title="没有找到匹配结果" detail="尝试缩短查询、切换关键词模式，或先导入包含相关内容的文档。" /> : <div className="search-results">
      {hits.map((hit, index) => <button className="search-result" key={hit.requirement.id} onClick={() => onSelect(hit.requirement)}>
        <span className="result-index">{String(index + 1).padStart(2, '0')}</span>
        <div className="result-content"><div className="result-meta"><span>REQ-{shortId(hit.requirement.id)}</span><span>{hit.requirement.discipline}</span><RiskBadge value={hit.requirement.risk} /></div><strong>{hit.requirement.original_text}</strong><p>{hit.requirement.document_name} · {hit.requirement.source_locator}</p><div className="rank-pills"><span>{hit.match_mode}匹配</span>{hit.lexical_rank && <span>关键词 #{hit.lexical_rank}</span>}{hit.semantic_rank && <span>向量 #{hit.semantic_rank}</span>}{hit.rerank_rank && <span className="rerank-pill">LLM 重排 #{hit.rerank_rank}</span>}<span>排序分 {hit.score.toFixed(4)}</span></div>{hit.rerank_rank && <p className="rerank-line">LLM：{hit.rerank_applicable ? '适用' : '不适用'}{hit.rerank_reason ? ` · ${hit.rerank_reason}` : ''}</p>}</div>
        <ArrowUpRight className="result-arrow" size={20} />
      </button>)}
    </div>}
    {!result && !busy && <div className="search-explainer"><Sparkles size={22} /><div><strong>排序分不是正确率</strong><p>当前分数仅用于同一查询内排序。本地哈希向量只是可离线运行的适配器验证，后续接入真实 Embedding API 后才适合评估语义检索质量。</p></div></div>}
  </div>
}
