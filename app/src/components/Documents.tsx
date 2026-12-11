import { useCallback, useEffect, useRef, useState } from 'react'
import { ArrowRight, Bot, CircleAlert, FileText, FileUp, GitCompare, LoaderCircle, Play, RefreshCw, ScanLine, Trash2, UploadCloud, X } from 'lucide-react'
import { POLL_INTERVAL_MS, pollJob, useJobs } from '../hooks/useJob'
import { api } from '../lib/api'
import { CHANGE_LABELS, DIFF_KIND_LABELS, comparableRunIds, diffHeadline, formatChange, groupDiff } from '../lib/candidateDiff'
import { formatBytes, formatTime, shortId, statusLabels } from '../lib/format'
import { canCancel, formatElapsed, formatProgress, isTerminal, jobErrorHint, jobStatusLabel, visibleJobs } from '../lib/jobStatus'
import { claimDetailScan, otherActiveJobs, rememberCreatedJob, rememberJob, releaseDetailScan, useKnownJobs } from '../lib/jobTracker'
import type { JobLike } from '../lib/jobTracker'
import { flaggedCandidates, formatCoverage, totalTokens } from '../lib/runStats'
import type { AnalysisDiff, AnalysisDiffItem, AnalysisJob, DocumentBlock, DocumentDetail, DocumentSummary, ExtractMode, ExtractionRun, ViewKey } from '../types'
import { EmptyState, InlineError, PageTitle, StatusBadge } from './Ui'

const modeLabels: Record<ExtractMode, string> = { rules: '仅规则通道', llm: '仅 LLM', hybrid: 'LLM + 规则安全网' }
const verdictLabels: Record<string, string> = { requirement: '需求', not_requirement: '非需求', uncertain: '不确定', missing: '未判定', not_processed: '未处理（达到上限）', skipped: '跳过', needs_ocr: '需 OCR', rule_hit: '规则命中', no_rule_hit: '无命中', rule_hit_uncovered: '规则补入' }
const blockKindLabels: Record<string, string> = { heading: '标题', paragraph: '段落', list_item: '列表项', table: '表格', header_footer: '页眉页脚', image_only_page: '无文本层页' }
const failureText = (reason: unknown, fallback: string) => (reason instanceof Error ? reason.message : fallback)

/** 差异里的一条。引文照接口给的显示；修改的逐项写"旧 → 新"，仅表述变化的并排写出两种表述。 */
function DiffItem({ item }: { item: AnalysisDiffItem }) {
  const current = item.target ?? item.base
  if (!current) return null
  const side = item.kind === 'removed' ? '基线' : '本次'
  const textsDiffer = Boolean(item.base && item.target && item.base.requirement_text !== item.target.requirement_text)
  return <article className="diff-item" data-kind={item.kind}>
    <div className="diff-item-meta"><span className={`diff-kind diff-kind-${item.kind}`}>{DIFF_KIND_LABELS[item.kind]}</span><span className={`source-tag ${current.source}`}>{current.source === 'llm' ? 'LLM' : '规则'}</span></div>
    <blockquote className="diff-quote">{current.quote}</blockquote>
    {item.kind === 'reworded'
      ? <div className="diff-reworded"><p><small>基线</small>{item.base?.requirement_text}</p><ArrowRight size={15} aria-hidden="true" /><p><small>本次</small>{item.target?.requirement_text}</p></div>
      : <>
        {textsDiffer && <p className="diff-text"><small>基线表述</small>{item.base?.requirement_text}</p>}
        {current.requirement_text !== current.quote && <p className="diff-text"><small>{side}表述</small>{current.requirement_text}</p>}
      </>}
    {item.kind === 'modified' && <ul className="diff-changes">{Object.entries(item.changes).map(([field, change]) => <li key={field}>{CHANGE_LABELS[field] || field}：{formatChange(field, change)}</li>)}</ul>}
    {item.requirement && <p className="diff-requirement">关联需求 REQ-{shortId(item.requirement.id)} · {statusLabels[item.requirement.workflow_state] || item.requirement.workflow_state}{item.requirement.human_edited ? ' · 已人工修改' : ''}</p>}
    {item.approved_missing && <p className="diff-missing" role="alert"><CircleAlert size={15} /> 已批准需求在本次运行中未再出现</p>}
  </article>
}

/** 重跑差异：两次抽取运行通过校验的输出的只读对比。只显示接口给的内容，不推算，也不改动任何需求。 */
function DiffPanel({ diff }: { diff: AnalysisDiff }) {
  const groups = groupDiff(diff.items)
  return <section className="diff-panel" aria-label="重跑差异">
    <div className="diff-heading"><h3>重跑差异</h3><span className="quiet-label">基线 {shortId(diff.base_run_id)} → 本次 {shortId(diff.target_run_id)}</span></div>
    <p className="diff-headline">{diffHeadline(diff.summary)}</p>
    <p className="diff-note">{diff.note}</p>
    {groups.length === 0 && <p className="diff-empty">两次运行通过校验的输出完全相同，没有需要列出的差异。</p>}
    {groups.map(group => <div className="diff-group" key={group.kind} data-kind={group.kind}>
      <h4>{group.label}<span className="count-label">{group.items.length}</span></h4>
      {group.items.map((item, index) => <DiffItem key={`${item.kind}-${item.target?.suggestion_id ?? item.base?.suggestion_id ?? index}`} item={item} />)}
    </div>)}
  </section>
}

function RunPanel({ run }: { run: ExtractionRun }) {
  const stats = run.stats
  return <section className="run-panel">
    <div className="panel-heading"><div><span className="section-kicker">EXTRACTION RUN</span><h2>{modeLabels[run.mode]} {run.status === 'failed' && <StatusBadge value="rejected" />}</h2></div><span className="quiet-label">{run.model || '无模型参与'} · {formatTime(run.created_at)}</span></div>
    {run.status === 'failed' && <InlineError message={run.error || '抽取运行失败'} />}
    <div className="run-strip">
      <div><span>块判定覆盖率</span><strong>{formatCoverage(run)}</strong></div>
      <div><span>LLM 建议通过</span><strong>{stats.llm_accepted}</strong></div>
      <div><span>校验门拒收</span><strong>{stats.llm_rejected}</strong></div>
      <div><span>需复核候选</span><strong>{flaggedCandidates(run)}</strong></div>
      <div><span>{run.mode === 'llm' ? '规则命中未覆盖块' : '安全网补入'}</span><strong>{run.mode === 'llm' ? stats.rule_hits_uncovered_blocks.length : stats.rule_candidates_added}</strong></div>
      <div><span>Token</span><strong>{totalTokens(run)}</strong></div>
    </div>
    <details className="run-details"><summary>判定明细与警告</summary>
      <p>{Object.entries(stats.verdicts).map(([key, value]) => `${verdictLabels[key] || key} ${value}`).join(' · ')}</p>
      {Object.keys(stats.rejected_by_reason).length > 0 && <p>拒收原因：{Object.entries(stats.rejected_by_reason).map(([key, value]) => `${key} ${value}`).join(' · ')}</p>}
      {stats.warnings.map(warning => <p key={warning} className="warning-line">{warning}</p>)}
    </details>
  </section>
}

/** 文档行里的任务徽标：状态文字，进行中且按单元调用时附上真实的单元计数。note 是鼠标悬停时的说明（例如这是哪一种模式的任务）。 */
function JobBadge({ job, note }: { job: JobLike; note?: string }) {
  const progress = !isTerminal(job.status) && job.units_total > 0 ? ` · ${job.units_done}/${job.units_total} 单元` : ''
  return <span className={`status-badge status-${job.status}`} data-job-status={job.status} title={note}>{jobStatusLabel(job)}{progress}</span>
}

interface JobCardProps {
  job: AnalysisJob
  pollError: string
  busy: boolean
  onCancel: () => void
  onRetry: () => void
  onRules: () => void
}

/** 文档详情里的任务卡片：状态与进度都来自任务对象，不推算、不补间。 */
function JobCard({ job, pollError, busy, onCancel, onRetry, onRules }: JobCardProps) {
  const inProgress = !isTerminal(job.status)
  const ended = !inProgress && job.status !== 'needs_review'
  const progress = formatProgress(job)
  const hint = jobErrorHint(job.error_code)
  const result = job.result
  return <div className="job-card" data-job-id={job.id}>
    <p className="job-status" role="status" aria-label="分析任务状态">{jobStatusLabel(job)}{progress ? ` · ${progress}` : ''}</p>
    <p className="job-meta"><span>{job.mode === 'rules' ? '规则通道 · 无模型参与' : job.model ? `模型 ${job.model}` : '未指定模型'}</span><span>模型调用 {job.llm_calls} 次</span><span>已用时 {formatElapsed(job.elapsed_ms)}</span></p>
    {inProgress && (job.cancel_requested
      ? <><button className="button button-secondary" disabled>正在取消</button><small className="job-hint">取消要等正在进行的模型调用返回，之后任务才会变成"已取消"。</small></>
      : <button className="button button-secondary" onClick={onCancel} disabled={busy}><X size={15} /> 取消分析</button>)}
    {pollError && <InlineError message={`读取任务状态失败：${pollError}（会继续重试）`} />}
    {job.status === 'needs_review' && result && <p className="job-result">新增 {result.requirements_created} 条候选{result.needs_review > 0 ? `，其中 ${result.needs_review} 条需复核` : ''}{result.duplicates_existing > 0 ? `，另有 ${result.duplicates_existing} 条与已有候选重复、未重复新增` : ''}。判定明细见上方运行面板。</p>}
    {job.status === 'cancelled' && <p className="job-result">任务已取消，没有写入任何需求候选。</p>}
    {(job.status === 'failed' || job.status === 'interrupted') && <InlineError message={job.error || jobStatusLabel(job)} />}
    {ended && hint && <p className="job-hint">{hint}</p>}
    {ended && <div className="job-retry">
      <button className="button button-secondary" onClick={onRetry} disabled={busy}><RefreshCw size={15} /> 重试</button>
      {job.mode !== 'rules' && <button className="button button-secondary" onClick={onRules} disabled={busy}>改用规则通道</button>}
      <small className="job-hint">{job.mode === 'rules' ? '重试会用规则通道新建一个任务，不需要模型。' : `重试会用同样的模式（${modeLabels[job.mode]}）新建任务并重新调用全部单元，不复用上一次已经返回的结果。改用规则通道是显式选择：新建一个规则任务，候选全部来自规则通道。`}</small>
    </div>}
  </div>
}

interface DialogProps {
  id: string
  focusBlockId: string | null
  llmConfigured: boolean
  /** 模型配置写错时后端给出的原因；未配置时是空串。两者都不能跑需要模型的分析，但说法不同。 */
  llmError: string
  onClose: () => void
  onChanged: () => Promise<void>
  notify: (message: string) => void
  onNavigate: (view: ViewKey) => void
}

export function DocumentDialog({ id, focusBlockId, llmConfigured, llmError, onClose, onChanged, notify, onNavigate }: DialogProps) {
  const ref = useRef<HTMLDialogElement>(null)
  const pageRef = useRef<HTMLDivElement>(null)
  const [document, setDocument] = useState<DocumentDetail | null>(null)
  const [blocks, setBlocks] = useState<DocumentBlock[]>([])
  const [page, setPage] = useState(1)
  const [focusId, setFocusId] = useState<string | null>(focusBlockId)
  const [showIds, setShowIds] = useState(false)
  const [flash, setFlash] = useState(false)
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const [mode, setMode] = useState<ExtractMode>('hybrid')
  const [busy, setBusy] = useState(false)
  // 已显示的重跑差异记着它是针对哪一次"最新运行"算的：文档最新一次运行变了，这份差异就是旧的，不再显示。
  const [diff, setDiff] = useState<{ latestRunId: string; data: AnalysisDiff | null; error: string } | null>(null)
  const [diffBusy, setDiffBusy] = useState(false)
  const load = useCallback(() => Promise.all([api.document(id), api.blocks(id)]).then(([detail, blockData]) => {
    setDocument(detail)
    setBlocks(blockData.items)
    // 详情里有这份文档最近的几个任务，都记下来：文档列表每行只带一个任务，同一份文档上其余还在进行的靠这里知道。
    for (const job of detail.jobs) rememberJob(job, { id, name: detail.name })
  }).catch(reason => setError(failureText(reason, '读取文档失败'))), [id])
  useEffect(() => {
    const dialog = ref.current
    dialog?.showModal()
    load()
    return () => dialog?.close()
  }, [load])
  useEffect(() => { setFocusId(focusBlockId) }, [focusBlockId])
  // 没有分页信息的文档（DOCX）所有块都算第 1 页，与查看器的单页全文一致。
  const noPageInfo = blocks.length > 0 && blocks.every(item => item.page == null)
  const pageOf = useCallback((block: DocumentBlock) => block.page ?? (noPageInfo ? 1 : null), [noPageInfo])
  useEffect(() => {
    const block = focusId ? blocks.find(item => item.id === focusId) : null
    if (!block) return
    const target = pageOf(block)
    if (target == null) return
    if (target !== page) { setPage(target); return }
    const frame = requestAnimationFrame(() => {
      pageRef.current?.querySelector<HTMLElement>('[data-focused="true"]')?.scrollIntoView({ block: 'center', behavior: 'smooth' })
      setFlash(true)
    })
    const timer = window.setTimeout(() => setFlash(false), 1400)
    return () => { cancelAnimationFrame(frame); window.clearTimeout(timer) }
  }, [focusId, blocks, page, pageOf])
  // 详情里的任务：还在进行的每 1.5 秒读一次；哪一个到终态都重新读取详情（运行面板、候选数都变了）并让外层刷新列表。
  // 不只盯着排在前面的那一个：同一份文档上可能同时有几个任务在进行（例如较早的模型任务还在调用，之后又建了一个规则任务）。
  const { jobs, errorOf, update: showJob } = useJobs(document?.jobs ?? [], {
    onUpdate: job => rememberJob(job, { id, name: document?.name ?? '' }),
    onFinished: () => { load(); onChanged().catch(reason => setError(failureText(reason, '刷新失败'))) },
  })
  const visible = visibleJobs(jobs)
  const start = async (nextMode: ExtractMode, retryOfJobId?: string) => {
    setBusy(true); setError(''); setNote('')
    try {
      const { job: created, created: fresh } = await api.createJob({ document_id: id, mode: nextMode, retry_of_job_id: retryOfJobId })
      const owner = { id, name: document?.name ?? '' }
      // 重复提交拿回来的是别人已经建好的那个任务，不算这里新建的。
      if (fresh) rememberCreatedJob(created, owner)
      else { rememberJob(created, owner); setNote('该文档已有进行中的分析任务') }
      load()
      await onChanged()
    } catch (reason) { setError(failureText(reason, '创建分析任务失败')) } finally { setBusy(false) }
  }
  // 模型未配置或配置写错时"开始 AI 分析"不建任务：需要模型的任务后端会直接拒绝，这里把人带到配置说明去（那里显示真正的原因）。
  const explain = () => {
    notify(llmError
      ? '模型配置有误：请按"模块与接入"里显示的原因修正 .env 并重启后再开始 AI 分析'
      : '未配置模型：请按模块与接入里的说明配置 .env 并重启后再开始 AI 分析')
    onClose()
    onNavigate('modules')
  }
  const cancel = async (target: AnalysisJob) => {
    setBusy(true); setError('')
    try {
      const fresh = await api.cancelJob(target.id)
      showJob(fresh)
      rememberJob(fresh)
      await onChanged()
    } catch (reason) {
      setError(failureText(reason, '取消分析失败'))
      // 取消可能因为任务刚好结束而被拒绝（409）：刷新成真实状态。
      onChanged().catch(() => undefined)
    } finally { setBusy(false) }
  }
  const focusCandidate = (blockIds: string[]) => { if (blockIds[0]) setFocusId(blockIds[0]) }
  const latestRunId = document?.runs[0]?.id ?? ''
  // 只有完成的运行才有可比的输出：旧库里可能留着失败的运行记录，它不算一次可比较的运行。
  const comparison = comparableRunIds(document?.runs ?? [])
  const canCompare = comparison !== null
  const shownDiff = diff && diff.latestRunId === latestRunId ? diff : null
  // 只读对比：完成的运行不足两次时不发请求（后端对这种情况回 409），按钮不可点并写明原因。差异回来时最新运行已经换人的一律不认。
  const compare = async () => {
    if (!comparison) return
    setDiffBusy(true)
    try {
      // 两次运行由这里指明：对比的就是界面看到的最近两次完成的运行，不交给接口的默认选择。
      const data = await api.analysisDiff(id, comparison)
      setDiff({ latestRunId, data, error: '' })
    } catch (reason) {
      setDiff({ latestRunId, data: null, error: failureText(reason, '读取重跑差异失败') })
    } finally { setDiffBusy(false) }
  }
  const pageBlocks = blocks.filter(item => pageOf(item) === page)
  return <dialog ref={ref} className="document-dialog" aria-label="文档解析详情" onCancel={event => { event.preventDefault(); onClose() }} onClick={event => { if (event.target === ref.current) onClose() }}>
    <div className="document-dialog-card">
      <div className="dialog-header"><div><span className="section-kicker">SOURCE DOCUMENT</span><h2>{document?.name || '正在读取文档'}</h2></div><button className="icon-button" onClick={onClose} aria-label="关闭文档"><X size={20} /></button></div>
      {error && <InlineError message={error} />}
      {!document && !error && <div className="loading-block"><LoaderCircle className="spin" size={24} /> 正在读取原文与定位信息…</div>}
      {document && <>
        <div className="parser-meta"><span>解析器 <code>{document.parser_version}</code></span><span>{document.block_count} 个块</span>{document.ocr_page_count > 0 && <span className="warning-line"><ScanLine size={13} /> {document.ocr_page_count} 页无文本层，需要 OCR</span>}</div>
        {document.runs[0] && <RunPanel run={document.runs[0]} />}
        <section className="job-panel" aria-label="分析任务">
          <div className="job-actions">
            {llmConfigured && <label className="select-field"><span className="sr-only">抽取模式</span><select aria-label="抽取模式" value={mode} onChange={event => setMode(event.target.value as ExtractMode)}>{(Object.keys(modeLabels) as ExtractMode[]).map(key => <option key={key} value={key}>{modeLabels[key]}</option>)}</select></label>}
            {llmConfigured
              ? <button className="button button-secondary" onClick={() => start(mode)} disabled={busy}>{busy ? <LoaderCircle className="spin" size={15} /> : <Bot size={15} />} {mode === 'rules' ? '用规则通道抽取' : '开始 AI 分析'}</button>
              : <><button className="button button-secondary" onClick={explain}><Bot size={15} /> 开始 AI 分析</button><button className="button button-secondary" onClick={() => start('rules')} disabled={busy}>{busy ? <LoaderCircle className="spin" size={15} /> : <Play size={15} />} 用规则通道抽取</button></>}
          </div>
          <small className="job-hint">{llmConfigured ? '抽取在后台进行，可以关闭对话框，进度显示在文档列表里。' : '规则通道不需要模型；需要模型的分析要先配置好模型。'}只新增候选，不改动已有人工评审。</small>
          {note && <p className="job-note" role="status">{note}</p>}
          {visible.length > 0 ? visible.map(job => <JobCard key={job.id} job={job} pollError={errorOf(job.id)} busy={busy} onCancel={() => cancel(job)} onRetry={() => start(job.mode, job.id)} onRules={() => start('rules', job.id)} />) : <p className="job-hint">这份文档还没有分析任务。</p>}
        </section>
        {/* 重跑差异单独成一块，不在任务面板里：差异里的引文带着"12 %"这样的数值，不是进度。 */}
        <section className="diff-section">
          <div className="diff-actions">
            <button className="button button-secondary" onClick={compare} disabled={diffBusy || !canCompare}>{diffBusy ? <LoaderCircle className="spin" size={15} /> : <GitCompare size={15} />} 对比最近两次分析</button>
            <small className="job-hint">{canCompare ? '只读对比最近两次完成的抽取运行通过校验的输出，不改动任何需求。' : '至少需要两次完成的抽取运行才能对比'}</small>
          </div>
          {shownDiff?.error && <InlineError message={shownDiff.error} />}
          {shownDiff?.data && <DiffPanel diff={shownDiff.data} />}
        </section>
        <div className="document-reader">
          <div className="page-tabs" aria-label="文档页面">{document.pages.map(item => <button key={item.page} className={page === item.page ? 'active' : ''} onClick={() => setPage(item.page)}>第 {item.page} 页</button>)}</div>
          <div className="source-page" ref={pageRef}>
            <div className="source-page-meta"><span>解析文本 · 只读{blocks.length ? ` · 本页 ${pageBlocks.length} 个块` : ''}</span><span className="viewer-tools"><label className="checkbox-field"><input type="checkbox" checked={showIds} onChange={event => setShowIds(event.target.checked)} /> 显示块编号</label><span>{document.requirement_count} 条需求候选</span></span></div>
            {blocks.length === 0 ? <pre>{document.pages.find(item => item.page === page)?.text}</pre> : pageBlocks.length === 0 ? <p className="empty-page">本页没有文本块{document.ocr_page_count > 0 ? '（可能是扫描页，需要 OCR）' : ''}。</p> : <div className="source-blocks-view">{pageBlocks.map(block => {
              const focused = focusId === block.id
              return <div key={block.id} className={`source-block${focused ? ' focused' : ''}${focused && flash ? ' flash' : ''}`} data-focused={focused} data-block-id={block.id} role="button" tabIndex={0} onClick={() => setFocusId(block.id)} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); setFocusId(block.id) } }}>
                {showIds && <code>{block.id} · {blockKindLabels[block.kind] || block.kind}</code>}
                {block.text}
              </div> })}</div>}
          </div>
          <aside className="document-requirements"><h3>本页候选</h3>{document.requirements.filter(item => item.source_locator.startsWith(`第 ${page} 页`)).map(item => <div className={`mini-requirement${focusId && item.block_ids.includes(focusId) ? ' active' : ''}`} key={item.id}><button className="mini-requirement-button" onClick={() => focusCandidate(item.block_ids)}><span>{item.source_locator}{item.needs_review && <b> · 需复核</b>}</span><p>{item.normalized_text !== item.original_text ? item.normalized_text : item.original_text}</p></button><StatusBadge value={item.workflow_state} /></div>)}{blocks.length > 0 && <small className="viewer-hint">点击候选或文本块可在左侧定位来源。</small>}</aside>
        </div>
      </>}
    </div>
  </dialog>
}

interface Props {
  documents: DocumentSummary[]
  llmConfigured: boolean
  llmError: string
  onPreview: (id: string) => void
  onChanged: () => Promise<void>
  notify: (message: string) => void
  onNavigate: (view: ViewKey) => void
}

export function Documents({ documents, llmConfigured, llmError, onPreview, onChanged, notify, onNavigate }: Props) {
  const input = useRef<HTMLInputElement>(null)
  const [uploadMode, setUploadMode] = useState<ExtractMode>('hybrid')
  const [uploading, setUploading] = useState(false)
  const [dragging, setDragging] = useState(false)
  const [error, setError] = useState('')
  // 列表轮询自己的失败原因：下一次刷新成功就清掉，不会盖住上传、删除这些操作的报错。
  const [pollError, setPollError] = useState('')
  const [notice, setNotice] = useState('')
  const [cancelling, setCancelling] = useState<string | null>(null)
  const refreshing = useRef(false)
  const known = useKnownJobs()
  // 记下每一行的当前任务（有进行中的任务时是其中最近创建的那个，否则是最近结束的那个）。它从进行中走到终态时的提示由 App 统一给出。
  // 规则任务常常在列表第一次刷新之前就结束，从"已创建"走到终态的提示也要出现。
  useEffect(() => {
    for (const item of documents) {
      if (item.last_job) rememberJob(item.last_job, item)
    }
  }, [documents])
  // 某一行换上一个没见过的当前任务时读一次这份文档的详情：同一份文档上可能同时有几个任务在进行，列表每行只带其中一个，其余的只有详情里有；
  // 页面重新加载之后更是只有这里能把它们找回来。本页面自己建的任务不必读——它之前的任务界面都已经见过。读失败就下次刷新再读。
  useEffect(() => {
    for (const item of documents) {
      const latest = item.last_job
      if (!latest || !claimDetailScan(latest.id)) continue
      api.document(item.id).then(
        detail => { for (const job of detail.jobs) rememberJob(job, { id: item.id, name: item.name }) },
        () => releaseDetailScan(latest.id),
      )
    }
  }, [documents])
  // 同一份文档上除了行里那一个之外还在进行的任务：列表接口看不到它们，只能一个一个轮询；它们结束时的刷新也从这里发出（提示同上，由 App 给出）。
  // 请求失败不在这里报：列表自己的刷新会报出同一个原因，下一次照常再读。
  const hidden = documents.flatMap(item => otherActiveJobs(known, item.id, item.last_job?.id))
  const hiddenKey = hidden.map(job => job.id).sort().join('\n')
  const refresh = useRef(onChanged)
  useEffect(() => { refresh.current = onChanged }, [onChanged])
  useEffect(() => {
    if (!hiddenKey) return
    const stops = hiddenKey.split('\n').map(id => pollJob(() => api.job(id), {
      onUpdate: job => rememberJob(job),
      onError: () => undefined,
      onFinished: () => { refresh.current().catch(() => undefined) },
    }))
    return () => { for (const stop of stops) stop() }
  }, [hiddenKey])
  // 有任务在进行就每 1.5 秒刷新一次列表：行里的当前任务，或者同一份文档上其余在进行的那几个。上一次刷新还没回来就跳过这一拍，不让请求叠起来。
  const active = documents.some(item => item.last_job && !isTerminal(item.last_job.status)) || hidden.length > 0
  useEffect(() => {
    if (!active) return
    const timer = window.setInterval(() => {
      if (refreshing.current) return
      refreshing.current = true
      onChanged().then(() => setPollError(''), reason => setPollError(failureText(reason, '刷新文档列表失败'))).finally(() => { refreshing.current = false })
    }, POLL_INTERVAL_MS)
    return () => window.clearInterval(timer)
  }, [active, onChanged])
  const upload = async (file?: File) => {
    if (!file) return
    setUploading(true); setError(''); setNotice('')
    // 未配置模型时不提供模式选择，界面已经写明"只做规则抽取"，所以由这里明确按规则通道上传。
    try {
      const result = await api.upload(file, llmConfigured ? uploadMode : 'rules')
      rememberCreatedJob(result.job, { id: result.id, name: result.name })
      notify(`已入库「${result.name}」，分析任务已创建`)
      // 运行记录不再随上传返回，这里只显示解析器自己的警告。
      const warnings = result.parser.warnings || []
      if (warnings.length) setNotice(warnings.join('；'))
      await onChanged()
    } catch (reason) {
      setError(failureText(reason, '上传失败'))
    } finally {
      setUploading(false)
      if (input.current) input.current.value = ''
    }
  }
  const cancel = async (job: JobLike) => {
    setCancelling(job.id); setError('')
    try { rememberJob(await api.cancelJob(job.id)); await onChanged() }
    catch (reason) {
      setError(failureText(reason, '取消分析失败'))
      // 任务可能刚好结束（后端返回 409）：刷新成真实状态。
      onChanged().catch(() => undefined)
    } finally { setCancelling(null) }
  }
  const remove = async (item: DocumentSummary) => {
    if (!window.confirm(`确定删除「${item.name}」及其需求候选？此操作会同步删除检索索引。`)) return
    setError('')
    try {
      await api.deleteDocument(item.id)
      notify('文档、需求候选及检索索引已删除')
      await onChanged()
    } catch (reason) { setError(failureText(reason, '删除失败')) }
  }
  return <div className="view-stack">
    <PageTitle title="文档中心" description="原始资料解析成带块编号、页码和坐标的 DocumentModel，每次抽取运行都可回查到块。重复内容按文件哈希拦截。" />
    <input ref={input} className="sr-only" type="file" accept=".txt,.md,.csv,.json,.pdf,.docx" onChange={event => upload(event.target.files?.[0])} aria-label="选择招标文档" />
    {/* 上传区本身是一个 button，模式选择和说明按钮都放在它外面。 */}
    {llmConfigured
      ? <div className="upload-mode"><label className="select-field"><span className="sr-only">上传抽取模式</span><select aria-label="上传抽取模式" value={uploadMode} onChange={event => setUploadMode(event.target.value as ExtractMode)}>{(Object.keys(modeLabels) as ExtractMode[]).map(key => <option key={key} value={key}>{modeLabels[key]}</option>)}</select></label><small>入库后按所选模式创建分析任务。</small></div>
      : <div className="upload-mode"><span className="upload-mode-note">{llmError ? '模型配置有误：上传后只做规则抽取' : 'LLM 未配置：上传后只做规则抽取'}</span><button className="button button-secondary" onClick={() => onNavigate('modules')}>查看模型配置说明</button></div>}
    <button className={`upload-zone ${dragging ? 'dragging' : ''}`} disabled={uploading} onClick={() => input.current?.click()} onDragOver={event => { event.preventDefault(); setDragging(true) }} onDragLeave={() => setDragging(false)} onDrop={event => { event.preventDefault(); setDragging(false); upload(event.dataTransfer.files[0]) }}>
      {uploading ? <LoaderCircle className="spin" size={30} /> : <UploadCloud size={30} />}
      <strong>{uploading ? '正在解析并入库…' : '选择或拖入一份招标文件'}</strong>
      <span>TXT / Markdown / CSV / JSON / PDF / DOCX · 单文件不超过 12 MB</span>
      <small>{llmConfigured ? '已配置模型：入库后由分析任务调用 LLM（会产生费用），扫描页只标记为需要 OCR' : '规则通道不需要模型；扫描页只会标记为需要 OCR，不会把空解析伪装成成功'}</small>
    </button>
    {error && <InlineError message={error} />}
    {pollError && <InlineError message={`刷新文档列表失败：${pollError}（有任务在进行，会继续重试）`} />}
    {notice && <div className="notice-line" role="status">{notice}</div>}
    <section className="panel document-list-panel">
      <div className="panel-heading"><div><span className="section-kicker">DOCUMENT REGISTRY</span><h2>已入库资料 <span className="count-label">{documents.length}</span></h2></div><span className="quiet-label">本地持久化 · 来源可回查</span></div>
      {documents.length === 0 ? <EmptyState title="还没有文档" detail="上传第一份资料后，需求候选会出现在评审工作台。" action={<button className="button button-primary" onClick={() => input.current?.click()}><FileUp size={16} /> 上传文档</button>} /> : <div className="document-list">
        {documents.map(item => {
          // 这一行里除了列表带的那一个之外还在进行的任务：同一份文档上同时有几个任务时列表只给一个，这里补上其余的徽标和取消按钮。
          const others = otherActiveJobs(known, item.id, item.last_job?.id)
          const cancellable: JobLike[] = [...(item.last_job && canCancel(item.last_job) ? [item.last_job] : []), ...others.filter(job => canCancel(job))]
          return <div className="document-row" key={item.id}>
            <span className="file-icon"><FileText size={20} /></span>
            <button className="document-name" onClick={() => onPreview(item.id)}><strong>{item.name}</strong><span>{item.sha256.slice(0, 12).toUpperCase()} · {formatBytes(item.size)} · {item.parser_version}{item.ocr_page_count > 0 ? ` · ${item.ocr_page_count} 页需 OCR` : ''}</span>{item.last_job && <JobBadge job={item.last_job} />}{others.map(job => <JobBadge key={job.id} job={job} note={`${modeLabels[job.mode]}的分析任务`} />)}</button>
            <div className="document-stat"><strong>{item.page_count}</strong><span>解析页</span></div>
            <div className="document-stat"><strong>{item.requirement_count}</strong><span>需求候选</span></div>
            <div className="document-model"><span>{item.embedding_model}</span><small>{formatTime(item.created_at)}</small></div>
            <div className="row-actions">
              {/* 只有一个能取消的任务时按钮就叫"取消分析"；同一份文档上有几个时带上模式，让人分清取消的是哪一个。 */}
              {cancellable.length === 1 && <button className="button button-quiet" onClick={() => cancel(cancellable[0])} disabled={cancelling === cancellable[0].id} aria-label={`取消分析 ${item.name}`}>取消分析</button>}
              {cancellable.length > 1 && cancellable.map(job => <button key={job.id} className="button button-quiet" onClick={() => cancel(job)} disabled={cancelling === job.id} aria-label={`取消分析 ${item.name}（${modeLabels[job.mode]}）`}>取消分析（{modeLabels[job.mode]}）</button>)}
              <button className="button button-quiet" onClick={() => onPreview(item.id)}>查看解析</button><button className="icon-button danger-button" onClick={() => remove(item)} aria-label={`删除 ${item.name}`}><Trash2 size={17} /></button></div>
          </div>
        })}
      </div>}
    </section>
  </div>
}
