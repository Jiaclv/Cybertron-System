import { useEffect, useRef, useState } from 'react'
import { Check, FileSearch, FileText, LoaderCircle, Save, X } from 'lucide-react'
import { api } from '../lib/api'
import type { ComplianceStatus, Requirement, WorkflowState } from '../types'
import { shortId } from '../lib/format'
import { InlineError, RiskBadge, StatusBadge } from './Ui'

interface Props {
  item: Requirement
  onClose: () => void
  onSaved: (item: Requirement) => Promise<void>
  onLocate: (documentId: string) => void
  onFindSimilar: (item: Requirement) => void
}

export function RequirementDrawer({ item, onClose, onSaved, onLocate, onFindSimilar }: Props) {
  const ref = useRef<HTMLDialogElement>(null)
  const [status, setStatus] = useState<ComplianceStatus>(item.compliance_status)
  const [workflow, setWorkflow] = useState<WorkflowState>(item.workflow_state)
  const [owner, setOwner] = useState(item.owner)
  const [note, setNote] = useState(item.review_note)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    const dialog = ref.current
    dialog?.showModal()
    return () => dialog?.close()
  }, [])
  const save = async (approve = false) => {
    if (approve && status === 'unknown') { setError('符合性仍为“待判断”，请先作出有依据的人工判断。'); return }
    setSaving(true); setError('')
    try {
      const result = await api.updateRequirement(item.id, { compliance_status: status, workflow_state: approve ? 'approved' : workflow, owner: owner.trim(), review_note: note.trim() })
      await onSaved(result.requirement)
      if (approve) onClose()
    } catch (reason) { setError(reason instanceof Error ? reason.message : '保存失败') } finally { setSaving(false) }
  }
  return <dialog ref={ref} className="requirement-dialog" aria-label={`需求 REQ-${shortId(item.id)} 评审详情`} onCancel={event => { event.preventDefault(); onClose() }} onClick={event => { if (event.target === ref.current) onClose() }}>
    <div className="requirement-drawer">
      <div className="dialog-header"><div><span className="section-kicker">REQUIREMENT / REV-{item.revision}</span><h2>REQ-{shortId(item.id)}</h2></div><button className="icon-button" onClick={onClose} aria-label="关闭需求详情"><X size={20} /></button></div>
      <div className="drawer-scroll">
        <div className="drawer-badges"><StatusBadge value={item.compliance_status} /><StatusBadge value={item.workflow_state} /><RiskBadge value={item.risk} />{item.mandatory && <span className="mandatory-tag">强制义务</span>}</div>
        <section className="evidence-section"><div className="drawer-section-title"><span>原文证据</span><button className="text-button" onClick={() => onLocate(item.document_id)}><FileText size={15} /> 查看来源文档</button></div><blockquote>{item.original_text}</blockquote><div className="evidence-meta"><span>{item.document_name}</span><strong>{item.source_locator}</strong></div></section>
        <div className="metadata-grid"><div><span>专业</span><strong>{item.discipline}</strong></div><div><span>需求分类</span><strong>{item.category}</strong></div><div><span>抽取方式</span><strong>{item.extraction_method}</strong></div><div><span>跨系统标识</span><strong>{item.id.slice(0, 18)}…</strong></div></div>
        <button className="similar-button" onClick={() => onFindSimilar(item)}><FileSearch size={17} /><span><strong>检索相似需求</strong><small>使用当前原文执行真实混合检索</small></span></button>
        <section className="review-form"><div className="drawer-section-title"><span>人工评审</span><small>保存后修订版本 +1</small></div>
          <div className="form-grid"><label>符合性判断<select value={status} onChange={event => setStatus(event.target.value as ComplianceStatus)}><option value="unknown">待判断</option><option value="met">符合</option><option value="partial">部分符合</option><option value="gap">存在偏差</option></select></label><label>工作流状态<select value={workflow} onChange={event => setWorkflow(event.target.value as WorkflowState)}><option value="pending">待评审</option><option value="in_review">评审中</option><option value="approved">已批准</option><option value="rejected">已驳回</option></select></label></div>
          <label>负责人<input value={owner} onChange={event => setOwner(event.target.value)} maxLength={80} placeholder="例如：王工 / 电气专业" /></label>
          <label>评审意见<textarea value={note} onChange={event => setNote(event.target.value)} maxLength={2000} rows={4} placeholder="记录偏差、假设、待澄清事项与适用证据…" /></label>
          {status === 'unknown' && <p className="form-hint">证据不足时保留“待判断”，系统不允许直接批准。</p>}
          {error && <InlineError message={error} />}
        </section>
      </div>
      <div className="drawer-footer"><button className="button button-secondary" disabled={saving} onClick={() => save(false)}>{saving ? <LoaderCircle className="spin" size={16} /> : <Save size={16} />} 保存评审</button><button className="button button-primary" disabled={saving || status === 'unknown' || item.workflow_state === 'approved'} onClick={() => save(true)}><Check size={16} /> {item.workflow_state === 'approved' ? '已批准' : '确认并批准'}</button></div>
    </div>
  </dialog>
}
