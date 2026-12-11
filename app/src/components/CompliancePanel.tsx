import { useCallback, useEffect, useRef, useState, type ChangeEvent } from 'react'
import { AlertTriangle, Ban, Check, LoaderCircle, RotateCcw, Sparkles, X } from 'lucide-react'
import { pollJob } from '../hooks/useJob'
import { api } from '../lib/api'
import { acceptFormOf, acceptOverrides, applicabilityNow, complianceJobStatusLabel, dateText, decisionText, evidenceCountText, evidenceKindLabel, formatScope, linesOf, listIssue, listOf, orderedCandidates, RERANK_STATUS_LABELS, staleEvidenceText, unusableOf, validationErrorText, type AcceptForm } from '../lib/compliance'
import { formatTime, shortId, statusLabels } from '../lib/format'
import { canCancel, isTerminal } from '../lib/jobStatus'
import type { AnalysisJob, ComplianceSuggestion, ComplianceStatus, EvidenceLink, Requirement, RequirementDetail, RetrievalSnapshot, SuggestionAcceptBody } from '../types'
import { InlineError, StatusBadge } from './Ui'

const failureText = (reason: unknown, fallback: string) => (reason instanceof Error ? reason.message : fallback)

/** 卡片默认显示最近这么多条，更多的给"显示全部"。 */
const CARD_LIMIT = 5

/**
 * 接受建议会改需求的修订版本，抽屉随之按 key 重新挂载并回到顶部。这里记下"下一次详情读回来时滚回建议面板"。
 * 滚回不能放在挂载的 effect 里：同一次提交里子组件的 effect 先于父组件执行，面板挂载时抽屉还没调用 showModal，
 * 没打开的 dialog 是 display:none，scrollIntoView 不起作用；等详情读回来时对话框早已打开。
 */
let scrollBackOnMount = false

interface Props {
  item: Requirement
  /** 抽屉读回的需求详情。抽屉挂载之后才去读，所以这里先是 null；读回来后建议和还在进行的任务从它同步过来。 */
  detail: RequirementDetail | null
  /** 抽屉读详情失败时的原因文字；没有失败是空串。读失败了就不再是"正在读取"：面板写出原因并给出重试。 */
  detailLoadError: string
  /** 重新读需求详情，由抽屉负责。 */
  onRetryDetail: () => void
  llmConfigured: boolean
  /** 模型配置写错时后端给出的原因；未配置时是空串。 */
  llmError: string
  /** 接受或驳回之后由抽屉的外层刷新列表、总览并提示。接受会改需求的修订版本。 */
  onSaved: (item: Requirement, message?: string) => Promise<void>
  /** 模型未配置或配置写错时点"生成符合性建议"：抽屉负责提示、关掉自己（它是模态对话框）再带人去"模块与接入"。 */
  onExplain: () => void
}

/** 接受表单。字段全部预填建议上的值（备注留空）：不改就是照模型的原样接受，改了的就是人工覆盖。 */
export interface SuggestionAcceptFormProps {
  form: AcceptForm
  busy: boolean
  error: string
  /** 被引用的证据里此刻已不能作为依据的条数；大于 0 时只有确认为"待判断"可以提交。 */
  unusable: number
  onChange: (patch: Partial<AcceptForm>) => void
  onConfirm: () => void
  onCancel: () => void
}

export function SuggestionAcceptForm({ form, busy, error, unusable, onChange, onConfirm, onCancel }: SuggestionAcceptFormProps) {
  // 被引用的证据此刻已不能作为依据时，后端只允许确认为待判断（这个结论不依赖证据）：给出别的结论会被 409 拒绝，这里先拦住并说明出路。
  const staleIssue = unusable > 0 && form.status !== 'unknown'
    ? `所引用的证据里有 ${unusable} 条此刻已不能作为依据：不能据此判定为“${statusLabels[form.status]}”。可以把建议状态改成“待判断”后确认，或者取消后重新生成建议。`
    : ''
  const issue = listIssue('澄清问题', linesOf(form.clarifications)) || listIssue('假设', linesOf(form.assumptions)) || staleIssue
  return <div className="compliance-form">
    <label>接受备注<textarea value={form.note} maxLength={2000} rows={2} placeholder="记录接受这条建议的依据；可以留空" onChange={event => onChange({ note: event.target.value })} /></label>
    <label>建议状态<select value={form.status} onChange={event => onChange({ status: event.target.value as ComplianceStatus })}><option value="unknown">待判断</option><option value="met">符合</option><option value="partial">部分符合</option><option value="gap">存在偏差</option></select></label>
    <label>偏差<textarea value={form.deviation} maxLength={2000} rows={3} onChange={event => onChange({ deviation: event.target.value })} /></label>
    <label>澄清问题<textarea value={form.clarifications} rows={3} placeholder="每行一条；清空表示没有" onChange={event => onChange({ clarifications: event.target.value })} /></label>
    <label>假设<textarea value={form.assumptions} rows={3} placeholder="每行一条；清空表示没有" onChange={event => onChange({ assumptions: event.target.value })} /></label>
    <p className="form-hint compliance-form-note">不改任何一项就是照模型的原样接受；改了的项记入审计（同时保留模型的原值）。</p>
    {issue && <p className="form-hint">{issue}</p>}
    {error && <InlineError message={error} />}
    <div className="candidate-form-actions">
      <button className="button button-primary" onClick={onConfirm} disabled={busy || Boolean(issue)}>{busy ? <LoaderCircle className="spin" size={15} /> : <Check size={15} />} 确认接受建议</button>
      <button className="button button-quiet" onClick={onCancel} disabled={busy}>取消接受建议</button>
    </div>
  </div>
}

export interface SuggestionRejectFormProps {
  reason: string
  busy: boolean
  error: string
  onChange: (reason: string) => void
  onConfirm: () => void
  onCancel: () => void
}

/** 驳回必须填原因：原因为空时"确认驳回建议"不可点。 */
export function SuggestionRejectForm({ reason, busy, error, onChange, onConfirm, onCancel }: SuggestionRejectFormProps) {
  return <div className="compliance-reject-box">
    <label>驳回建议原因<textarea value={reason} maxLength={500} rows={3} placeholder="写明为什么不采纳这条建议；会记入审计" onChange={event => onChange(event.target.value)} /></label>
    {error && <InlineError message={error} />}
    <div className="candidate-form-actions">
      <button className="button button-danger" onClick={onConfirm} disabled={busy || !reason.trim()}>{busy ? <LoaderCircle className="spin" size={15} /> : <Ban size={15} />} 确认驳回建议</button>
      <button className="button button-quiet" onClick={onCancel} disabled={busy}>取消驳回建议</button>
    </div>
  </div>
}

/**
 * 建议引用和检索到的证据：列表取快照里的全部候选（包括没被引用的不适用证据），来源、适用范围、日期和名次都在快照里。
 * 快照里的"是否适用"是生成那一刻的判断，落库后不再变；unusable 是接口按读取这一刻给出的、被引用的证据里现在已不能作为依据的（引用 → 原因），
 * 这些条目在列表里标出来，标题里的"可用"条数也写明是生成时的。
 * 检索不到任何候选时照样渲染：向量路为空的提示和本地哈希向量的说明写在这里，"为什么没有证据"要能从卡片上看到（检索页在同样的情况下也有提示）。
 */
function EvidenceList({ snapshot, links, unusable }: { snapshot: RetrievalSnapshot | null | undefined; links: EvidenceLink[]; unusable: ReadonlyMap<string, string> }) {
  if (!snapshot) return null
  const candidates = orderedCandidates(snapshot)
  const all = listOf(snapshot.candidates)
  const usable = all.filter(candidate => candidate.applicable).length
  const gone = candidates.filter(candidate => unusable.has(candidate.ref)).length
  const texts = new Map(listOf(links).map(link => [link.ref, link.text] as const))
  const rerankLabel = snapshot.rerank_status === 'skipped' ? '' : RERANK_STATUS_LABELS[snapshot.rerank_status] || snapshot.rerank_status
  return <div className="compliance-evidence">
    <div className="compliance-evidence-title"><span>{evidenceCountText(all.length, usable, gone)}</span>{rerankLabel && <small>{rerankLabel}</small>}</div>
    {rerankLabel && snapshot.rerank_status === 'rejected' && <p className="compliance-note">重排没有采用：{snapshot.rerank_error || '未说明原因'}。下面按融合排序列出。</p>}
    {snapshot.vector_warning && <p className="compliance-note">向量路为空：{snapshot.vector_warning}</p>}
    {candidates.length === 0 && <p className="compliance-note">这次检索没有召回任何证据。</p>}
    <ul className="evidence-candidates">{candidates.map(candidate => {
      // 被引用的证据才带正文；接口最多给 500 字，这里不多显示。
      const text = candidate.cited ? (texts.get(candidate.ref) || '').slice(0, 500) : ''
      // 接口说这条此刻已不能作为依据：标出来，适用性一栏接着写现在的原因。
      const nowReason = unusable.get(candidate.ref)
      return <li key={candidate.ref} className={`evidence-candidate${candidate.applicable ? '' : ' inapplicable'}${nowReason === undefined ? '' : ' unusable'}`} data-applicable={candidate.applicable ? 'true' : 'false'} data-cited={candidate.cited ? 'true' : 'false'} data-unusable={nowReason === undefined ? 'false' : 'true'}>
        <div className="candidate-head"><span className="evidence-kind">{evidenceKindLabel(candidate.kind)}</span><strong>{candidate.title}</strong>{candidate.cited && <span className="cited-tag">已引用</span>}{nowReason !== undefined && <span className="unusable-tag">现已不能作为依据</span>}</div>
        <dl className="candidate-meta">
          <dt>来源</dt><dd>{candidate.source_ref || '—'}</dd>
          <dt>适用范围</dt><dd>{formatScope(candidate.scope)}</dd>
          {/* 证据条目的生效日期是 YYYY-MM-DD；历史需求的生效日期是批准时间，换算成本地时间。 */}
          <dt>生效日期</dt><dd>{dateText(candidate.valid_from)}</dd>
          <dt>失效日期</dt><dd>{dateText(candidate.valid_until)}</dd>
          <dt>版本</dt><dd>{candidate.version || '—'}</dd>
          <dt>适用性</dt><dd>{applicabilityNow(candidate, nowReason)}</dd>
        </dl>
        <div className="rank-pills">
          {typeof candidate.keyword_rank === 'number' && <span>关键词 #{candidate.keyword_rank}</span>}
          {typeof candidate.vector_rank === 'number' && <span>向量 #{candidate.vector_rank}</span>}
          <span>融合 #{candidate.fused_rank}</span>
          {typeof candidate.rerank_rank === 'number' && <span className="rerank-pill">LLM 重排 #{candidate.rerank_rank}</span>}
        </div>
        {candidate.reason && <p className="rerank-reason">LLM：{candidate.reason}</p>}
        {text && <p className="candidate-text">{text}</p>}
      </li>
    })}</ul>
    {snapshot.embedding?.provider === 'local' && <p className="compliance-note">本地哈希向量只用于链路联调，不代表语义召回质量。</p>}
  </div>
}

interface CardProps {
  suggestion: ComplianceSuggestion
  /** 这张卡片上展开的表单；null 表示没有展开。 */
  open: 'accept' | 'reject' | null
  busy: string
  error: string
  form: AcceptForm
  rejectReason: string
  onOpen: (kind: 'accept' | 'reject') => void
  onClose: () => void
  onFormChange: (patch: Partial<AcceptForm>) => void
  onConfirmAccept: () => void
  onConfirmUnknown: () => void
  onRejectReasonChange: (reason: string) => void
  onConfirmReject: () => void
}

/**
 * 一条建议的卡片。先看门 C 的结论：被拒收的建议头部写明原因，不提供接受；其余显示模型建议的状态。
 * 接受与驳回只在决定还是"待处理"时提供；证据已失效的建议不能再被接受，但可以驳回。
 * 被引用的证据此刻已不能作为依据、但还没有让建议失效的（过了失效日期、需求类别被改了）：卡片写明，证据列表里标出是哪几条，
 * 接受表单只放行"确认为待判断"。
 */
function SuggestionCard({ suggestion, open, busy, error, form, rejectReason, onOpen, onClose, onFormChange, onConfirmAccept, onConfirmUnknown, onRejectReasonChange, onConfirmReject }: CardProps) {
  const rejected = suggestion.validation_status === 'rejected'
  const pending = suggestion.decision === 'pending'
  const stale = Boolean(suggestion.invalidated_at)
  const canAccept = pending && !stale && suggestion.validation_status === 'accepted'
  const canConfirmUnknown = pending && !stale && suggestion.validation_status === 'unknown_no_evidence'
  const canReject = pending && suggestion.validation_status !== 'unknown_no_evidence'
  const working = busy !== ''
  // 快照里的适用性是生成那一刻的；被引用的证据现在还能不能用，以接口按读取这一刻给出的为准。
  const unusable = unusableOf(suggestion)
  const unusableNote = staleEvidenceText(suggestion, unusable.size)
  const listText = (items: string[]) => (items.length ? items.map((item, index) => <span key={index} className="compliance-list-item">{item}</span>) : '—')
  return <article className={`compliance-card${rejected ? ' rejected' : ''}`} data-suggestion-id={suggestion.id} data-validation-status={suggestion.validation_status} data-decision={suggestion.decision}>
    <div className="compliance-card-head">
      {rejected
        ? <span className="compliance-rejected"><Ban size={14} /> 建议被校验门拒收</span>
        : <><StatusBadge value={suggestion.status} /><span className="compliance-card-kind">模型建议</span></>}
      <span className="compliance-card-meta">{suggestion.model || '未调用模型'} · {formatTime(suggestion.created_at)}</span>
    </div>
    {rejected && <ul className="compliance-errors">{listOf(suggestion.validation_errors).map((reason, index) => <li key={index}>{validationErrorText(reason)}</li>)}</ul>}
    <p className="compliance-decision">决定：{decisionText(suggestion)}</p>
    {stale && <p className="compliance-invalidated"><AlertTriangle size={14} /> 所依赖的证据已失效{suggestion.invalid_reason ? `：${suggestion.invalid_reason}` : ''}</p>}
    {unusableNote && <p className="compliance-warning"><AlertTriangle size={14} /> {unusableNote}</p>}
    <dl className="compliance-blocks">
      <div><dt>判断理由</dt><dd>{suggestion.reason_summary || '—'}</dd></div>
      <div><dt>偏差</dt><dd>{suggestion.deviation || '—'}</dd></div>
      <div><dt>假设</dt><dd>{listText(listOf(suggestion.assumptions).filter(item => typeof item === 'string'))}</dd></div>
      <div><dt>澄清问题</dt><dd>{listText(listOf(suggestion.clarifications).filter(item => typeof item === 'string'))}</dd></div>
    </dl>
    <EvidenceList snapshot={suggestion.retrieval_snapshot} links={suggestion.evidence_links} unusable={unusable} />
    {canAccept && (open === 'accept'
      ? <SuggestionAcceptForm form={form} busy={busy === 'accept'} error={error} unusable={unusable.size} onChange={onFormChange} onConfirm={onConfirmAccept} onCancel={onClose} />
      : open !== 'reject' && <div className="compliance-card-actions">
        <button className="button button-primary" onClick={() => onOpen('accept')} disabled={working}><Check size={15} /> 接受建议</button>
        {canReject && <button className="button button-secondary" onClick={() => onOpen('reject')} disabled={working}><Ban size={15} /> 驳回建议</button>}
      </div>)}
    {/* 没有适用证据的建议只能确认为"证据不足"（符合性保持待判断），没有接受表单，也不能改成别的状态。 */}
    {canConfirmUnknown && <div className="compliance-card-actions"><p className="compliance-note">没有可用的证据：确认之后符合性保持待判断，仍然不能批准。</p><button className="button button-primary" onClick={onConfirmUnknown} disabled={working}><Check size={15} /> 确认证据不足</button></div>}
    {/* 被门 C 拒收、或证据已失效的待处理建议不能接受，但可以驳回。 */}
    {canReject && (open === 'reject'
      ? <SuggestionRejectForm reason={rejectReason} busy={busy === 'reject'} error={error} onChange={onRejectReasonChange} onConfirm={onConfirmReject} onCancel={onClose} />
      : !canAccept && <div className="compliance-card-actions"><button className="button button-secondary" onClick={() => onOpen('reject')} disabled={working}><Ban size={15} /> 驳回建议</button></div>)}
  </article>
}

const EMPTY_FORM: AcceptForm = { note: '', status: 'unknown', deviation: '', clarifications: '', assumptions: '' }

/**
 * 抽屉里的符合性建议面板：生成（后台任务）、任务状态、建议卡片、检索到的证据、接受与驳回。
 * 建议只是建议——生成不改需求，只有人工接受才改需求的正式符合性。
 * 面板自己维护建议和任务两份状态：抽屉读回详情时同步过来，之后以最近一次拿到的为准。
 */
export function CompliancePanel({ item, detail, detailLoadError, onRetryDetail, llmConfigured, llmError, onSaved, onExplain }: Props) {
  const panelRef = useRef<HTMLElement>(null)
  const alive = useRef(true)
  const [suggestions, setSuggestions] = useState<ComplianceSuggestion[]>(() => listOf(detail?.compliance_suggestions))
  const [job, setJob] = useState<AnalysisJob | null>(() => detail?.compliance_job ?? null)
  const [rerank, setRerank] = useState(false)
  // 哪一个操作正在进行（generate / accept / reject / cancel）：进行期间面板里的按钮都不可点。
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [pollError, setPollError] = useState('')
  const [detailError, setDetailError] = useState('')
  const [showAll, setShowAll] = useState(false)
  // 展开中的表单属于哪一条建议（id 加种类）；出错的也是这一条。
  const [openForm, setOpenForm] = useState<{ id: string; kind: 'accept' | 'reject' } | null>(null)
  const [activeId, setActiveId] = useState('')
  const [form, setForm] = useState<AcceptForm>(EMPTY_FORM)
  const [rejectReason, setRejectReason] = useState('')
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  // 详情读回来（抽屉挂载后才去读）时同步：建议以详情为准；任务保留本地记着的那个，没有才取详情里最近的那个——
  // 详情读回来时任务还在进行的话，下面接着轮询，页面刷新或保存评审导致的重新挂载都能接上。
  // 接受建议之后抽屉重新挂载并回到顶部：也在这里滚回面板（见 scrollBackOnMount）。
  useEffect(() => {
    if (!detail) return
    setSuggestions(listOf(detail.compliance_suggestions))
    setJob(current => current ?? detail.compliance_job ?? null)
    if (scrollBackOnMount) {
      scrollBackOnMount = false
      panelRef.current?.scrollIntoView({ block: 'start' })
    }
  }, [detail])
  const reload = useCallback(async (requirementId: string) => {
    try {
      const fresh = await api.requirementDetail(requirementId)
      if (alive.current) { setSuggestions(listOf(fresh.compliance_suggestions)); setDetailError('') }
    } catch (reason) {
      if (alive.current) setDetailError(failureText(reason, '读取符合性建议失败'))
    }
  }, [])
  const inProgress = job !== null && !isTerminal(job.status)
  const activeJobId = inProgress ? job.id : null
  // 还在进行的任务每 1.5 秒读一次。以任务 id 为依赖：detail 每次刷新都会换对象，拿它做依赖会让轮询反复重启。
  useEffect(() => {
    if (!activeJobId) return
    return pollJob(() => api.job(activeJobId), {
      onUpdate: next => { if (alive.current) { setJob(next); setPollError('') } },
      onError: message => { if (alive.current) setPollError(message) },
      // 到终态：重新读详情，建议以读回来的为准（成功时多了一条；失败、取消、中断时没有写入任何建议）。
      onFinished: next => {
        if (!alive.current) return
        setJob(next); setPollError('')
        void reload(item.id)
      },
    })
  }, [activeJobId, item.id, reload])
  // 任务在进行，或者它没有产出建议（失败、取消、中断）时显示任务状态这一行。
  const jobLine = job && (inProgress || !suggestions.some(suggestion => suggestion.job_id === job.id)) ? job : null
  const cards = showAll ? suggestions : suggestions.slice(0, CARD_LIMIT)

  const generate = async () => {
    setBusy('generate'); setError('')
    try {
      // 同一条需求、同一个重排选项已有进行中的任务时后端不新建，返回 200 和那个任务：一样接着轮询它。
      const { job: created } = await api.createComplianceJob(item.id, rerank)
      if (alive.current) { setJob(created); setPollError('') }
    } catch (reason) {
      if (alive.current) setError(failureText(reason, '生成符合性建议失败'))
    } finally { if (alive.current) setBusy('') }
  }
  const cancel = async () => {
    if (!job) return
    setBusy('cancel'); setError('')
    try {
      const fresh = await api.cancelJob(job.id)
      if (alive.current) setJob(fresh)
    } catch (reason) {
      if (alive.current) setError(failureText(reason, '取消建议任务失败'))
      // 取消可能因为任务刚好结束而被拒绝（409）：轮询会把它刷新成真实状态。
    } finally { if (alive.current) setBusy('') }
  }
  // 接受（包括"确认证据不足"）：需求与修订版本变了，抽屉会按 key 重新挂载，面板随之重建并重新读详情，所以这里不用更新本地状态；
  // 只在 onSaved 之前记下"重新挂载后滚回面板"。
  const accept = async (suggestion: ComplianceSuggestion, body: SuggestionAcceptBody, task: 'accept' | 'confirm') => {
    setBusy(task); setError('')
    try {
      const result = await api.acceptSuggestion(item.id, suggestion.id, body)
      scrollBackOnMount = true
      await onSaved(result.requirement, `REQ-${shortId(item.id)} 已接受符合性建议：${statusLabels[result.suggestion.status] || result.suggestion.status}（修订版本 ${result.requirement.revision}）`)
    } catch (reason) {
      scrollBackOnMount = false
      if (alive.current) setError(failureText(reason, '接受建议失败'))
    } finally { if (alive.current) setBusy('') }
  }
  const confirmAccept = (suggestion: ComplianceSuggestion) => {
    if (suggestion.validation_status !== 'accepted') return
    // 被引用的证据此刻已不能作为依据时只能确认为待判断（后端对别的结论是 409）。表单的按钮已经拦住，这里再挡一次。
    if (unusableOf(suggestion).size > 0 && form.status !== 'unknown') return
    void accept(suggestion, acceptOverrides(suggestion, form), 'accept')
  }
  const confirmUnknown = (suggestion: ComplianceSuggestion) => {
    // 没有适用证据的建议只能确认为待判断：不带状态（带了别的值后端是 409）。
    void accept(suggestion, {}, 'confirm')
  }
  const confirmReject = async (suggestion: ComplianceSuggestion) => {
    const reason = rejectReason.trim()
    if (!reason) return
    setBusy('reject'); setError('')
    try {
      const result = await api.rejectSuggestion(item.id, suggestion.id, reason)
      if (!alive.current) return
      setOpenForm(null); setActiveId(''); setRejectReason('')
      // 需求没有变（修订版本不变），抽屉不会重新挂载：用响应里的建议更新本地列表，再让外层刷新列表和总览。
      setSuggestions(list => list.map(current => current.id === result.suggestion.id ? result.suggestion : current))
      await onSaved(result.requirement, `REQ-${shortId(item.id)} 已驳回符合性建议`)
    } catch (failure) {
      if (alive.current) setError(failureText(failure, '驳回建议失败'))
    } finally { if (alive.current) setBusy('') }
  }
  const open = (suggestion: ComplianceSuggestion, kind: 'accept' | 'reject') => {
    setError(''); setActiveId(suggestion.id); setRejectReason('')
    setForm(kind === 'accept' ? acceptFormOf(suggestion) : EMPTY_FORM)
    setOpenForm({ id: suggestion.id, kind })
  }
  const closeForm = () => { setOpenForm(null); setActiveId(''); setRejectReason(''); setError('') }
  const onFormChange: (patch: Partial<AcceptForm>) => void = patch => setForm(current => ({ ...current, ...patch }))
  const toggleRerank = (event: ChangeEvent<HTMLInputElement>) => setRerank(event.target.checked)
  const card = (suggestion: ComplianceSuggestion) => {
    const mine = openForm?.id === suggestion.id
    return <SuggestionCard
      key={suggestion.id}
      suggestion={suggestion}
      open={mine ? openForm.kind : null}
      busy={activeId === suggestion.id ? busy : ''}
      error={activeId === suggestion.id ? error : ''}
      form={form}
      rejectReason={rejectReason}
      onOpen={kind => open(suggestion, kind)}
      onClose={closeForm}
      onFormChange={onFormChange}
      onConfirmAccept={() => confirmAccept(suggestion)}
      onConfirmUnknown={() => confirmUnknown(suggestion)}
      onRejectReasonChange={setRejectReason}
      onConfirmReject={() => { void confirmReject(suggestion) }}
    />
  }
  return <section ref={panelRef} className="compliance-panel" aria-label="符合性建议">
    <div className="drawer-section-title"><span>符合性建议</span><small>生成不改需求，人工接受才改</small></div>
    <p className="compliance-subtitle">证据来自已批准的历史需求和证据条目；建议只是建议，人工接受后才改变正式符合性。</p>
    <div className="compliance-actions">
      <button className="button button-primary" onClick={() => { if (llmConfigured) void generate(); else onExplain() }} disabled={busy !== '' || inProgress}>{busy === 'generate' ? <LoaderCircle className="spin" size={15} /> : <Sparkles size={15} />} 生成符合性建议</button>
      <label className="checkbox-field"><input type="checkbox" checked={rerank} onChange={toggleRerank} disabled={busy !== '' || inProgress} /> 启用 LLM 重排</label>
    </div>
    {/* 未配置或配置写错时按钮照样可点，但不发那个注定被拒绝的请求：点击由抽屉带人去配置说明。 */}
    {!llmConfigured && <p className="form-hint">{llmError ? '模型配置有误：请先按“模块与接入”里的原因修正 .env 并重启，再生成符合性建议。' : '模型未配置：点“生成符合性建议”会带你去配置说明。'}</p>}
    {error && !activeId && <InlineError message={error} />}
    {jobLine && <div className="compliance-job" data-job-id={jobLine.id}>
      <p className="compliance-job-status" role="status" aria-label="建议任务状态" data-job-status={jobLine.status}>{inProgress && <LoaderCircle className="spin" size={14} />}<span>{complianceJobStatusLabel(jobLine)}</span></p>
      {/* 真实的调用计数：N 是已经返回的模型调用数，M 是创建时计划的调用上限。不换算成百分比，也不估算进度。 */}
      <p className="compliance-job-meta">模型调用 {jobLine.llm_calls} 次（计划最多 {jobLine.units_total} 次）</p>
      {canCancel(jobLine) && <button className="button button-secondary" onClick={() => { void cancel() }} disabled={busy !== ''}><X size={15} /> 取消建议任务</button>}
      {jobLine.status === 'cancelled' && <p className="compliance-note">任务已取消，没有写入任何建议。</p>}
      {(jobLine.status === 'failed' || jobLine.status === 'interrupted') && <InlineError message={jobLine.error || complianceJobStatusLabel(jobLine)} />}
    </div>}
    {pollError && <InlineError message={`读取建议任务状态失败：${pollError}（会继续重试）`} />}
    {detailError && <InlineError message={`读取符合性建议失败：${detailError}`} />}
    {/* 抽屉第一次读详情就失败了：写出原因并给出重试。不能写成"还没有生成过"（不知道有没有），也不能停在"正在读取"。 */}
    {suggestions.length === 0 && (detailLoadError
      ? <div className="compliance-load-failed">
        <InlineError message={`读取需求详情失败：${detailLoadError}。符合性建议暂时无法显示。`} />
        <button className="button button-secondary" onClick={onRetryDetail}><RotateCcw size={14} /> 重试</button>
      </div>
      : <p className="compliance-empty">{detail || detailError ? '还没有生成过符合性建议。' : '正在读取符合性建议…'}</p>)}
    {suggestions.length > 0 && <div className="compliance-cards">{cards.map(card)}</div>}
    {suggestions.length > CARD_LIMIT && <button className="text-button compliance-show-all" onClick={() => setShowAll(value => !value)}>{showAll ? '只显示最近 5 条' : `显示全部 ${suggestions.length} 条`}</button>}
  </section>
}
