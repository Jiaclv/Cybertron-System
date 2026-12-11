import { useEffect, useRef, useState, type ChangeEvent, type KeyboardEvent } from 'react'
import { AlertTriangle, ArrowLeft, ArrowRight, Ban, Check, CircleCheck, CircleAlert, FileSearch, FileText, LoaderCircle, Pencil, RotateCcw, Save, ShieldCheck, X } from 'lucide-react'
import { useRequirementDetail } from '../hooks/useRequirementDetail'
import { api } from '../lib/api'
import { RISK_LABELS, candidateChanges, candidateFormOf, formatParameter, type CandidateForm } from '../lib/candidateDiff'
import { explainWithoutModel } from '../lib/compliance'
import { auditDetailText, shortId } from '../lib/format'
import type { ComplianceStatus, Requirement, RequirementDetail, Taxonomy, ViewKey, WorkflowState } from '../types'
import { CompliancePanel } from './CompliancePanel'
import { InlineError, RiskBadge, StatusBadge } from './Ui'

const kindLabels: Record<string, string> = { heading: '标题', paragraph: '段落', list_item: '列表项', table: '表格', header_footer: '页眉页脚', image_only_page: '无文本层页' }
const approvedHint = '已批准的需求不能修改候选内容；需要修改请先把工作流状态改回‘评审中’。'

// 标签集只向后端读一次，之后复用：抽屉每换一条需求、每保存一次都会重挂，不缓存的话每一次都要重新请求。读失败就清掉，下一次点"修改候选"再试。
let taxonomyRequest: Promise<Taxonomy> | null = null
function loadTaxonomy(): Promise<Taxonomy> {
  taxonomyRequest ??= api.taxonomy().catch(reason => { taxonomyRequest = null; throw reason })
  return taxonomyRequest
}

/** 下拉的选项：标签集里的名称。当前值不在标签集里（例如旧草稿的标签）时补成一个选项，免得一打开表单就显示成别的标签；当前值为空时给一个"未设置"。 */
function selectOptions(names: string[], current: string): string[] {
  if (!current) return ['', ...names]
  return names.includes(current) ? names : [current, ...names]
}

const failureText = (reason: unknown, fallback: string) => (reason instanceof Error ? reason.message : fallback)

/** 表单里用文本框、下拉填的字段；强制义务是复选框，参数与标准在这一版只展示、不编辑。 */
type TextField = Exclude<keyof CandidateForm, 'mandatory' | 'parameters' | 'standards'>

interface Props {
  item: Requirement
  position: { index: number; total: number }
  onClose: () => void
  /** 保存之后由外层刷新列表并提示；message 是这次操作的提示，不传时是评审保存的"已保存，修订版本 N"。 */
  onSaved: (item: Requirement, message?: string) => Promise<void>
  onStep: (offset: 1 | -1) => void
  onLocate: (item: Requirement) => void
  onFindSimilar: (item: Requirement) => void
  llmConfigured: boolean
  /** 模型配置写错时后端给出的原因；未配置时是空串。 */
  llmError: string
  onNavigate: (view: ViewKey) => void
  notify: (message: string) => void
}

/** 来源块这一段：读到详情后列出每个块；读取中如实写正在加载；读失败写出原因并给出重试，不停在"正在加载"。 */
export function SourceBlocks({ detail, loadError, onRetry }: { detail: RequirementDetail | null; loadError: string; onRetry: () => void }) {
  if (loadError && !detail) {
    return <p className="loading-line"><CircleAlert size={13} /><span>需求详情读取失败：{loadError}</span><button className="text-button" onClick={onRetry}><RotateCcw size={13} /> 重试</button></p>
  }
  if (!detail?.blocks?.length) return <p className="loading-line">{detail ? null : <><LoaderCircle className="spin" size={13} /> 正在加载来源块…</>}</p>
  return <section className="source-blocks"><div className="drawer-section-title"><span>来源块 · {detail.blocks.length}</span><small>页码与边界由解析器生成</small></div><div className="block-list">{detail.blocks.map(block => <div key={block.id}><code>{block.id}</code> · {block.page ? `第 ${block.page} 页` : '无页码'} · {kindLabels[block.kind] || block.kind}<p>{block.text}</p></div>)}</div></section>
}

export function RequirementDrawer({ item, position, onClose, onSaved, onStep, onLocate, onFindSimilar, llmConfigured, llmError, onNavigate, notify }: Props) {
  const ref = useRef<HTMLDialogElement>(null)
  const [status, setStatus] = useState<ComplianceStatus>(item.compliance_status)
  const [workflow, setWorkflow] = useState<WorkflowState>(item.workflow_state)
  const [owner, setOwner] = useState(item.owner)
  const [note, setNote] = useState(item.review_note)
  // 哪一个操作正在进行（review / accept / edit / reject / clear）：进行期间其余按钮都不可点，按钮上是真实的状态而不是进度。
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [candidateError, setCandidateError] = useState('')
  // 需求详情挂载后才去读：读到之前是 null，读失败时 loadError 是原因（不再是"正在读取"），retry 重新读。
  const { detail, loadError: detailLoadError, retry: retryDetail } = useRequirementDetail(item.id)
  const [taxonomy, setTaxonomy] = useState<Taxonomy | null>(null)
  const [taxonomyError, setTaxonomyError] = useState('')
  const [editing, setEditing] = useState(false)
  const [form, setForm] = useState<CandidateForm>(() => candidateFormOf(item))
  const [rejecting, setRejecting] = useState(false)
  const [rejectReason, setRejectReason] = useState('')
  useEffect(() => {
    const dialog = ref.current
    dialog?.showModal()
    let alive = true
    loadTaxonomy().then(data => { if (alive) setTaxonomy(data) }, reason => { if (alive) setTaxonomyError(failureText(reason, '读取标签集失败')) })
    return () => { alive = false; dialog?.close() }
  }, [item.id])
  const restated = Boolean(item.normalized_text) && item.normalized_text !== item.original_text
  const fromLLM = item.source === 'llm'
  const approved = item.workflow_state === 'approved'
  const rejected = item.workflow_state === 'rejected'
  const accepted = approved || item.workflow_state === 'in_review'
  // 驳回原因只在审计里：取最近一条驳回记录。读不到记录时不编原因，只写"已驳回"。
  const rejectAudit = rejected ? detail?.audits.find(event => event.action === 'candidate_rejected') : undefined
  const recordedReason = rejectAudit ? auditDetailText(rejectAudit.detail, 'reason') : null
  const changes = candidateChanges(item, form)
  const textBlank = !form.normalized_text.trim()
  // 接口约定 parameters / standards 是数组。直接改接口可能让库里留下 null（界面自己只发数组）：渲染不跟着崩，
  // 也不把它显示成"没有参数"，而是写明这一项的数据无效。
  const parameters = Array.isArray(item.parameters) ? item.parameters : []
  const standards = Array.isArray(item.standards) ? item.standards : []
  const brokenLists = [!Array.isArray(item.parameters) && '参数', !Array.isArray(item.standards) && '标准引用'].filter(Boolean).join('、')
  const update = (key: TextField) => (event: ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) =>
    setForm(current => ({ ...current, [key]: event.target.value }))
  const toggleMandatory = (event: ChangeEvent<HTMLInputElement>) => setForm(current => ({ ...current, mandatory: event.target.checked }))
  const save = async (approve = false) => {
    if (approve && status === 'unknown') { setError('符合性仍为“待判断”，请先作出有依据的人工判断。'); return }
    setBusy('review'); setError('')
    try {
      const result = await api.updateRequirement(item.id, { compliance_status: status, workflow_state: approve ? 'approved' : workflow, owner: owner.trim(), review_note: note.trim() })
      await onSaved(result.requirement)
      if (approve) onClose()
    } catch (reason) { setError(failureText(reason, '保存失败')) } finally { setBusy('') }
  }
  const clearFlag = async () => {
    setBusy('clear'); setError('')
    try {
      const result = await api.updateRequirement(item.id, { clear_review: true })
      await onSaved(result.requirement)
    } catch (reason) { setError(failureText(reason, '操作失败')) } finally { setBusy('') }
  }
  const accept = async () => {
    setBusy('accept'); setCandidateError('')
    try {
      const result = await api.acceptCandidate(item.id)
      await onSaved(result.requirement, `REQ-${shortId(item.id)} 已接受，进入评审（修订版本 ${result.requirement.revision}）`)
    } catch (reason) { setCandidateError(failureText(reason, '接受候选失败')) } finally { setBusy('') }
  }
  const startEditing = () => { setForm(candidateFormOf(item)); setEditing(true); setRejecting(false); setRejectReason(''); setCandidateError('') }
  const saveCandidate = async () => {
    if (!changes) return
    setBusy('edit'); setCandidateError('')
    try {
      const result = await api.updateRequirement(item.id, changes)
      await onSaved(result.requirement, `REQ-${shortId(item.id)} 已人工修改，修订版本 ${result.requirement.revision}`)
    } catch (reason) { setCandidateError(failureText(reason, '保存修改失败')) } finally { setBusy('') }
  }
  const startRejecting = () => { setRejecting(true); setRejectReason(''); setEditing(false); setCandidateError('') }
  const confirmReject = async () => {
    const reason = rejectReason.trim()
    if (!reason) return
    setBusy('reject'); setCandidateError('')
    try {
      const result = await api.rejectCandidate(item.id, reason)
      // 驳回之后这条已经不在默认的矩阵里：先让外层刷新列表，再关掉抽屉，不停在它上面。
      try { await onSaved(result.requirement, `REQ-${shortId(item.id)} 已驳回`) } finally { onClose() }
    } catch (failure) { setCandidateError(failureText(failure, '驳回候选失败')) } finally { setBusy('') }
  }
  const onKeyDown = (event: KeyboardEvent<HTMLDialogElement>) => {
    const target = event.target as HTMLElement
    if (target.closest('input, textarea, select')) return
    if (event.key === 'ArrowRight') { event.preventDefault(); onStep(1) }
    if (event.key === 'ArrowLeft') { event.preventDefault(); onStep(-1) }
  }
  // 模型未配置或配置写错时"生成符合性建议"不建任务（需要模型的任务后端会直接拒绝）：提示 → 关掉抽屉 → 去"模块与接入"。
  // 顺序不能变：抽屉是渲染在视图之外的模态对话框，不先关掉它会一直盖在模块页上。
  const explainCompliance = () => explainWithoutModel(llmError, '生成符合性建议', { notify, close: onClose, navigate: onNavigate })
  // 风险等级的取值是 high / medium / low：选项文字用中文名，提交的值不变。
  const optionText = (key: string, name: string) => (key === 'risk' ? RISK_LABELS[name] || name : name)
  const renderSelect = (label: string, key: 'category' | 'discipline' | 'risk' | 'risk_type', names: string[]) => <label>{label}
    <select value={form[key]} onChange={update(key)}>{selectOptions(names, form[key]).map(name => <option key={name} value={name}>{name ? optionText(key, name) : '未设置'}</option>)}</select>
  </label>
  return <dialog ref={ref} className="requirement-dialog" aria-label={`需求 REQ-${shortId(item.id)} 评审详情`} onCancel={event => { event.preventDefault(); onClose() }} onClick={event => { if (event.target === ref.current) onClose() }} onKeyDown={onKeyDown}>
    <div className="requirement-drawer">
      <div className="dialog-header"><div><span className="section-kicker">REQUIREMENT / REV-{item.revision} · 第 {position.index + 1} / {position.total} 条</span><h2>REQ-{shortId(item.id)}</h2></div><div className="step-nav"><button className="button button-quiet" onClick={() => onStep(-1)} disabled={position.index <= 0} aria-label="上一条" title="上一条（←）"><ArrowLeft size={15} /></button><button className="button button-quiet" onClick={() => onStep(1)} disabled={position.index >= position.total - 1} aria-label="下一条" title="下一条（→）"><ArrowRight size={15} /></button><button className="icon-button" onClick={onClose} aria-label="关闭需求详情"><X size={20} /></button></div></div>
      <div className="drawer-scroll">
        {rejected && <div className="reject-banner" role="status"><Ban size={15} /><span>已驳回{recordedReason ? ` · 原因：${recordedReason}` : detail ? '' : ' · 正在读取原因…'}</span></div>}
        <div className="drawer-badges"><StatusBadge value={item.compliance_status} /><StatusBadge value={item.workflow_state} /><RiskBadge value={item.risk} />{item.mandatory && <span className="mandatory-tag">强制义务</span>}{item.needs_review && <span className="review-tag">需复核</span>}{item.human_edited && <span className="edited-tag">已人工修改</span>}</div>
        {item.needs_review && <div className="review-flag" role="alert"><AlertTriangle size={16} /><span>{item.review_reason || '这条候选需要人工复核。'}</span><button className="button button-secondary" onClick={clearFlag} disabled={busy !== ''}>{busy === 'clear' ? <LoaderCircle className="spin" size={14} /> : <Check size={14} />} 已复核，清除标记</button></div>}
        {restated && <section className="evidence-section restated"><div className="drawer-section-title"><span>规范化需求{fromLLM ? '（LLM 重述，评审对象）' : ''}</span></div><p className="restated-text">{item.normalized_text}</p></section>}
        <section className="evidence-section"><div className="drawer-section-title"><span>原文证据</span><small className={fromLLM ? 'verified' : ''}>{fromLLM ? <><ShieldCheck size={13} /> 逐字校验通过</> : '规则片段'}</small><button className="text-button" onClick={() => onLocate(item)}><FileText size={15} /> 在原文中定位</button></div><blockquote>{item.original_text}</blockquote><div className="evidence-meta"><span>{item.document_name}</span><strong>{item.source_locator}</strong></div></section>
        <div className="metadata-grid">
          <div><span>专业</span><strong>{item.discipline}</strong></div>
          <div><span>需求分类</span><strong>{item.category}</strong></div>
          <div><span>抽取来源</span><strong>{fromLLM ? `LLM · ${item.model || '—'}` : '规则通道'}</strong></div>
          <div><span>提示词版本</span><strong>{item.prompt_version || '—'}</strong></div>
          <div><span>风险类型</span><strong>{item.risk_type || '—'}</strong></div>
          <div><span>不确定性</span><strong title={item.uncertainty_reason || ''}>{item.uncertainty_reason || '—'}</strong></div>
          <div><span>强制表达</span><strong>{item.modality || (item.mandatory ? '—' : '无')}</strong></div>
          <div><span>标题上下文</span><strong title={detail?.suggestion?.context || ''}>{detail?.suggestion?.context || '—'}</strong></div>
        </div>
        <section className="evidence-section candidate-params"><div className="drawer-section-title"><span>参数与标准</span></div>
          {brokenLists && <InlineError message={`这条需求的${brokenLists}数据无效（接口返回了空值，应为数组），可能是被直接改过接口。请让管理员修正这条记录；在修正之前这里不显示${brokenLists}。`} />}
          {!brokenLists && parameters.length === 0 && standards.length === 0 ? <p className="params-empty">这条候选没有结构化参数或标准引用。</p> : <>
            {parameters.length > 0 && <ul className="param-list">{parameters.map((parameter, index) => <li key={index}>{formatParameter(parameter)}</li>)}</ul>}
            {standards.length > 0 && <div className="standard-chips">{standards.map((standard, index) => <span key={index} className="standard-chip">{standard.code}</span>)}</div>}
          </>}
        </section>
        {item.risk_reason && <p className="reason-line"><RiskBadge value={item.risk} /><span>{item.risk_reason}</span></p>}
        <SourceBlocks detail={detail} loadError={detailLoadError} onRetry={retryDetail} />
        <button className="similar-button" onClick={() => onFindSimilar(item)}><FileSearch size={17} /><span><strong>检索相似需求</strong><small>使用当前原文执行真实混合检索</small></span></button>
        {/* 符合性建议面板：与当前需求同屏，能看到检索到的证据、建议状态、偏差、假设与澄清问题。详情读失败时面板写出原因并给出重试。 */}
        <CompliancePanel item={item} detail={detail} detailLoadError={detailLoadError} onRetryDetail={retryDetail} llmConfigured={llmConfigured} llmError={llmError} onSaved={onSaved} onExplain={explainCompliance} />
        <section className="candidate-actions"><div className="drawer-section-title"><span>候选操作</span><small>接受、修改、驳回都记入审计</small></div>
          <div className="candidate-action-buttons">
            <button className="button button-primary" onClick={accept} disabled={busy !== '' || accepted} title={accepted ? '候选已经接受过（评审中或已批准），无需再次接受' : '接受这条候选，进入评审'}>{busy === 'accept' ? <LoaderCircle className="spin" size={15} /> : <CircleCheck size={15} />} 接受候选</button>
            <button className="button button-secondary" onClick={startEditing} disabled={busy !== '' || approved} title={approved ? approvedHint : '修改规范化需求与标签'}>{busy === 'edit' ? <LoaderCircle className="spin" size={15} /> : <Pencil size={15} />} 修改候选</button>
            <button className="button button-secondary" onClick={startRejecting} disabled={busy !== '' || approved || rejected} title={approved ? '已批准的需求不能驳回：请先把工作流状态改回评审中' : rejected ? '这条候选已驳回；要重新进入评审请点“接受候选”' : '驳回这条候选，必须填写原因'}>{busy === 'reject' ? <LoaderCircle className="spin" size={15} /> : <Ban size={15} />} 驳回候选</button>
          </div>
          {approved && <p className="form-hint">{approvedHint}</p>}
          {candidateError && !editing && !rejecting && <InlineError message={candidateError} />}
        </section>
        {editing && <section className="candidate-form"><div className="drawer-section-title"><span>修改候选</span><small>保存后修订版本 +1，并记入审计</small></div>
          {taxonomyError && <InlineError message={`标签集读取失败：${taxonomyError}。现在只能保留原有标签，请稍后再试。`} />}
          <label>规范化需求<textarea value={form.normalized_text} onChange={update('normalized_text')} maxLength={1000} rows={3} /></label>
          {textBlank && <p className="form-hint">规范化需求不能为空。</p>}
          <div className="form-grid">
            {renderSelect('需求分类', 'category', Object.keys(taxonomy?.categories ?? {}))}
            {renderSelect('专业', 'discipline', Object.keys(taxonomy?.disciplines ?? {}))}
            <label className="check-label"><input type="checkbox" checked={form.mandatory} onChange={toggleMandatory} /> 强制义务</label>
            <label>强制表达<input value={form.mandatory ? form.modality : ''} disabled={!form.mandatory} maxLength={40} placeholder={form.mandatory ? '例如：应、必须、不得' : '不强制时没有强制表达'} onChange={update('modality')} /></label>
            {renderSelect('风险等级', 'risk', Object.keys(taxonomy?.risk_levels ?? {}))}
            {renderSelect('风险类型', 'risk_type', Object.keys(taxonomy?.risk_types ?? {}))}
          </div>
          <label>风险理由<textarea value={form.risk_reason} onChange={update('risk_reason')} maxLength={500} rows={3} placeholder="这条需求的风险依据；没有可以留空" /></label>
          {candidateError && <InlineError message={candidateError} />}
          <div className="candidate-form-actions">
            <button className="button button-primary" onClick={saveCandidate} disabled={busy !== '' || textBlank || !changes}>{busy === 'edit' ? <LoaderCircle className="spin" size={15} /> : <Save size={15} />} 保存修改</button>
            <button className="button button-quiet" onClick={() => { setEditing(false); setCandidateError('') }} disabled={busy !== ''}>取消修改</button>
          </div>
        </section>}
        {rejecting && <div className="reject-box"><div className="drawer-section-title"><span>驳回候选</span><small>原因会写进审计，必填</small></div>
          <label>驳回原因<textarea value={rejectReason} onChange={event => setRejectReason(event.target.value)} maxLength={500} rows={3} placeholder="写明这条候选为什么不能进入评审" /></label>
          {candidateError && <InlineError message={candidateError} />}
          <div className="candidate-form-actions">
            <button className="button button-danger" onClick={confirmReject} disabled={busy !== '' || !rejectReason.trim()}>{busy === 'reject' ? <LoaderCircle className="spin" size={15} /> : <Ban size={15} />} 确认驳回</button>
            <button className="button button-quiet" onClick={() => { setRejecting(false); setRejectReason(''); setCandidateError('') }} disabled={busy !== ''}>取消驳回</button>
          </div>
        </div>}
        <section className="review-form"><div className="drawer-section-title"><span>人工评审</span><small>保存后修订版本 +1，并自动清除复核标记</small></div>
          <div className="form-grid"><label>符合性判断<select value={status} onChange={event => setStatus(event.target.value as ComplianceStatus)}><option value="unknown">待判断</option><option value="met">符合</option><option value="partial">部分符合</option><option value="gap">存在偏差</option></select></label>
            {/* 驳回必须带原因，走上面的"驳回候选"，所以这里不再提供"已驳回"；当前就是已驳回的只照实显示，不能在表单里再选它。 */}
            <label>工作流状态<select value={workflow} onChange={event => setWorkflow(event.target.value as WorkflowState)}><option value="pending">待评审</option><option value="in_review">评审中</option><option value="approved">已批准</option>{workflow === 'rejected' && <option value="rejected" disabled>已驳回</option>}</select></label></div>
          <label>负责人<input value={owner} onChange={event => setOwner(event.target.value)} maxLength={80} placeholder="例如：王工 / 绝缘与试验" /></label>
          <label>评审意见<textarea value={note} onChange={event => setNote(event.target.value)} maxLength={2000} rows={4} placeholder="记录偏差、假设、待澄清事项与适用证据…" /></label>
          {status === 'unknown' && <p className="form-hint">证据不足时保留“待判断”，系统不允许直接批准。</p>}
          {error && <InlineError message={error} />}
        </section>
      </div>
      <div className="drawer-footer"><button className="button button-secondary" disabled={busy !== ''} onClick={() => save(false)}>{busy === 'review' ? <LoaderCircle className="spin" size={16} /> : <Save size={16} />} 保存评审</button><button className="button button-primary" disabled={busy !== '' || status === 'unknown' || item.workflow_state === 'approved'} onClick={() => save(true)}><Check size={16} /> {item.workflow_state === 'approved' ? '已批准' : '确认并批准'}</button></div>
    </div>
  </dialog>
}
