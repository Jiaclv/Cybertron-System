import { useEffect, useRef, useState, type KeyboardEvent } from 'react'
import { AlertTriangle, ArrowLeft, ArrowRight, Check, FileSearch, FileText, LoaderCircle, Save, ShieldCheck, X } from 'lucide-react'
import { api } from '../lib/api'
import type { ComplianceStatus, Requirement, RequirementDetail, WorkflowState } from '../types'
import { shortId } from '../lib/format'
import { InlineError, RiskBadge, StatusBadge } from './Ui'

const kindLabels: Record<string, string> = { heading: '标题', paragraph: '段落', list_item: '列表项', table: '表格', header_footer: '页眉页脚', image_only_page: '无文本层页' }

interface Props {
  item: Requirement
  position: { index: number; total: number }
  onClose: () => void
  onSaved: (item: Requirement) => Promise<void>
  onStep: (offset: 1 | -1) => void
  onLocate: (item: Requirement) => void
  onFindSimilar: (item: Requirement) => void
}

export function RequirementDrawer({ item, position, onClose, onSaved, onStep, onLocate, onFindSimilar }: Props) {
  const ref = useRef<HTMLDialogElement>(null)
  const [status, setStatus] = useState<ComplianceStatus>(item.compliance_status)
  const [workflow, setWorkflow] = useState<WorkflowState>(item.workflow_state)
  const [owner, setOwner] = useState(item.owner)
  const [note, setNote] = useState(item.review_note)
  const [saving, setSaving] = useState(false)
  const [clearing, setClearing] = useState(false)
  const [error, setError] = useState('')
  const [detail, setDetail] = useState<RequirementDetail | null>(null)
  useEffect(() => {
    const dialog = ref.current
    dialog?.showModal()
    api.requirementDetail(item.id).then(setDetail).catch(() => setDetail(null))
    return () => dialog?.close()
  }, [item.id])
  const restated = Boolean(item.normalized_text) && item.normalized_text !== item.original_text
  const fromLLM = item.source === 'llm'
  const save = async (approve = false) => {
    if (approve && status === 'unknown') { setError('符合性仍为“待判断”，请先作出有依据的人工判断。'); return }
    setSaving(true); setError('')
    try {
      const result = await api.updateRequirement(item.id, { compliance_status: status, workflow_state: approve ? 'approved' : workflow, owner: owner.trim(), review_note: note.trim() })
      await onSaved(result.requirement)
      if (approve) onClose()
    } catch (reason) { setError(reason instanceof Error ? reason.message : '保存失败') } finally { setSaving(false) }
  }
  const clearFlag = async () => {
    setClearing(true); setError('')
    try {
      const result = await api.updateRequirement(item.id, { clear_review: true })
      await onSaved(result.requirement)
    } catch (reason) { setError(reason instanceof Error ? reason.message : '操作失败') } finally { setClearing(false) }
  }
  const onKeyDown = (event: KeyboardEvent<HTMLDialogElement>) => {
    const target = event.target as HTMLElement
    if (target.closest('input, textarea, select')) return
    if (event.key === 'ArrowRight') { event.preventDefault(); onStep(1) }
    if (event.key === 'ArrowLeft') { event.preventDefault(); onStep(-1) }
  }
  return <dialog ref={ref} className="requirement-dialog" aria-label={`需求 REQ-${shortId(item.id)} 评审详情`} onCancel={event => { event.preventDefault(); onClose() }} onClick={event => { if (event.target === ref.current) onClose() }} onKeyDown={onKeyDown}>
    <div className="requirement-drawer">
      <div className="dialog-header"><div><span className="section-kicker">REQUIREMENT / REV-{item.revision} · 第 {position.index + 1} / {position.total} 条</span><h2>REQ-{shortId(item.id)}</h2></div><div className="step-nav"><button className="button button-quiet" onClick={() => onStep(-1)} disabled={position.index <= 0} aria-label="上一条" title="上一条（←）"><ArrowLeft size={15} /></button><button className="button button-quiet" onClick={() => onStep(1)} disabled={position.index >= position.total - 1} aria-label="下一条" title="下一条（→）"><ArrowRight size={15} /></button><button className="icon-button" onClick={onClose} aria-label="关闭需求详情"><X size={20} /></button></div></div>
      <div className="drawer-scroll">
        <div className="drawer-badges"><StatusBadge value={item.compliance_status} /><StatusBadge value={item.workflow_state} /><RiskBadge value={item.risk} />{item.mandatory && <span className="mandatory-tag">强制义务</span>}{item.needs_review && <span className="review-tag">需复核</span>}</div>
        {item.needs_review && <div className="review-flag" role="alert"><AlertTriangle size={16} /><span>{item.review_reason || '这条候选需要人工复核。'}</span><button className="button button-secondary" onClick={clearFlag} disabled={clearing}>{clearing ? <LoaderCircle className="spin" size={14} /> : <Check size={14} />} 已复核，清除标记</button></div>}
        {restated && <section className="evidence-section restated"><div className="drawer-section-title"><span>规范化需求{fromLLM ? '（LLM 重述，评审对象）' : ''}</span></div><p className="restated-text">{item.normalized_text}</p></section>}
        <section className="evidence-section"><div className="drawer-section-title"><span>原文证据</span><small className={fromLLM ? 'verified' : ''}>{fromLLM ? <><ShieldCheck size={13} /> 逐字校验通过</> : '规则片段'}</small><button className="text-button" onClick={() => onLocate(item)}><FileText size={15} /> 在原文中定位</button></div><blockquote>{item.original_text}</blockquote><div className="evidence-meta"><span>{item.document_name}</span><strong>{item.source_locator}</strong></div></section>
        <div className="metadata-grid">
          <div><span>专业</span><strong>{item.discipline}</strong></div>
          <div><span>需求分类</span><strong>{item.category}</strong></div>
          <div><span>抽取来源</span><strong>{fromLLM ? `LLM · ${item.model || '—'}` : '规则通道'}</strong></div>
          <div><span>提示词版本</span><strong>{item.prompt_version || '—'}</strong></div>
          <div><span>风险类型</span><strong>{item.risk_type || '—'}</strong></div>
          <div><span>置信度</span><strong>{item.confidence == null ? '—' : `${Math.round(item.confidence * 100)}%`}</strong></div>
          <div><span>强制表达</span><strong>{item.modality || (item.mandatory ? '—' : '无')}</strong></div>
          <div><span>标题上下文</span><strong title={detail?.suggestion?.context || ''}>{detail?.suggestion?.context || '—'}</strong></div>
        </div>
        {item.risk_reason && <p className="reason-line"><RiskBadge value={item.risk} /><span>{item.risk_reason}</span></p>}
        {detail?.blocks?.length ? <section className="source-blocks"><div className="drawer-section-title"><span>来源块 · {detail.blocks.length}</span><small>页码与边界由解析器生成</small></div><div className="block-list">{detail.blocks.map(block => <div key={block.id}><code>{block.id}</code> · {block.page ? `第 ${block.page} 页` : '无页码'} · {kindLabels[block.kind] || block.kind}<p>{block.text}</p></div>)}</div></section> : <p className="loading-line">{detail ? null : <><LoaderCircle className="spin" size={13} /> 正在加载来源块…</>}</p>}
        <button className="similar-button" onClick={() => onFindSimilar(item)}><FileSearch size={17} /><span><strong>检索相似需求</strong><small>使用当前原文执行真实混合检索</small></span></button>
        <section className="review-form"><div className="drawer-section-title"><span>人工评审</span><small>保存后修订版本 +1，并自动清除复核标记</small></div>
          <div className="form-grid"><label>符合性判断<select value={status} onChange={event => setStatus(event.target.value as ComplianceStatus)}><option value="unknown">待判断</option><option value="met">符合</option><option value="partial">部分符合</option><option value="gap">存在偏差</option></select></label><label>工作流状态<select value={workflow} onChange={event => setWorkflow(event.target.value as WorkflowState)}><option value="pending">待评审</option><option value="in_review">评审中</option><option value="approved">已批准</option><option value="rejected">已驳回</option></select></label></div>
          <label>负责人<input value={owner} onChange={event => setOwner(event.target.value)} maxLength={80} placeholder="例如：王工 / 绝缘与试验" /></label>
          <label>评审意见<textarea value={note} onChange={event => setNote(event.target.value)} maxLength={2000} rows={4} placeholder="记录偏差、假设、待澄清事项与适用证据…" /></label>
          {status === 'unknown' && <p className="form-hint">证据不足时保留“待判断”，系统不允许直接批准。</p>}
          {error && <InlineError message={error} />}
        </section>
      </div>
      <div className="drawer-footer"><button className="button button-secondary" disabled={saving} onClick={() => save(false)}>{saving ? <LoaderCircle className="spin" size={16} /> : <Save size={16} />} 保存评审</button><button className="button button-primary" disabled={saving || status === 'unknown' || item.workflow_state === 'approved'} onClick={() => save(true)}><Check size={16} /> {item.workflow_state === 'approved' ? '已批准' : '确认并批准'}</button></div>
    </div>
  </dialog>
}
