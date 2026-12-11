import { CHANGE_LABELS, formatChange } from './candidateDiff'
import { evidenceKindLabel } from './compliance'

export const statusLabels: Record<string, string> = {
  unknown: '待判断', met: '符合', partial: '部分符合', gap: '存在偏差',
  pending: '待评审', in_review: '评审中', approved: '已批准', rejected: '已驳回',
  // 分析任务的状态。"待评审"是任务完成后的状态，不是需求上的"需复核"标记。
  queued: '排队中', running: '进行中', validating: '校验并写入',
  needs_review: '分析完成，待评审', failed: '分析失败', cancelled: '已取消', interrupted: '已中断',
}

const modeNames: Record<string, string> = { rules: '规则通道', llm: '仅 LLM', hybrid: 'LLM + 规则安全网' }
// 评审字段与候选字段的中文名：需求评审已更新的 detail 用前者，候选已人工修改的 detail 用后者。
const changeLabels: Record<string, string> = { compliance_status: '符合性', workflow_state: '工作流', owner: '负责人', review_note: '评审意见', ...CHANGE_LABELS }
const auditNames: Record<string, string> = {
  document_ingested: '文档完成结构化', document_deleted: '文档已删除', embedding_reindexed: '向量索引已重建', extraction_run: '抽取运行',
  analysis_job_created: '分析任务已创建', analysis_job_failed: '分析任务失败', analysis_job_cancelled: '分析任务已取消', analysis_job_interrupted: '分析任务已中断',
  candidate_accepted: '候选已接受', candidate_rejected: '候选已驳回', candidate_edited: '候选已人工修改',
  evidence_created: '证据已录入', evidence_revoked: '证据已撤销',
  compliance_suggestion_generated: '符合性建议已生成', compliance_suggestion_accepted: '符合性建议已接受',
  compliance_suggestion_rejected: '符合性建议已驳回', compliance_suggestion_invalidated: '符合性建议已失效',
}
// 没有按预期完成的动作（评审改动、候选的接受 / 驳回 / 人工修改、任务失败 / 取消 / 中断）在总览的活动列表里用提醒色。
const auditWarnings = new Set(['requirement_updated', 'candidate_accepted', 'candidate_rejected', 'candidate_edited', 'analysis_job_failed', 'analysis_job_cancelled', 'analysis_job_interrupted'])
// 分析任务的错误码在审计摘要里写成人能读的原因；不认识的码原样显示。
const jobErrorNames: Record<string, string> = {
  llm_not_configured: '未配置模型', llm_configuration_invalid: '模型或任务配置有误', no_blocks: '文档没有可分析的文本块',
  call_budget_exceeded: '超过调用上限', input_budget_exceeded: '超过输入 token 上限', time_budget_exceeded: '超过任务时长上限',
  llm_call_failed: '模型调用失败', embedding_unavailable: '向量计算失败', internal_error: '未预期的错误',
}

function parseDetail(detail: string): Record<string, unknown> | null {
  try { return objectOf(JSON.parse(detail)) } catch { return null }
}

const textOf = (value: unknown) => (typeof value === 'string' ? value : '')
const countOf = (value: unknown) => (typeof value === 'number' && Number.isFinite(value) ? value : 0)
/** 一个 JSON 对象（不是数组、不是 null）；不是就返回 null。 */
const objectOf = (value: unknown): Record<string, unknown> | null => (typeof value === 'object' && value !== null && !Array.isArray(value)) ? value as Record<string, unknown> : null

/** 审计 detail 是 JSON 字符串；取其中一个文本字段，不是 JSON 对象或字段不是字符串时返回 null。 */
export function auditDetailText(detail: string, key: string): string | null {
  const event = parseDetail(detail)
  return event ? textOf(event[key]) || null : null
}

/** 审计动作在总览里的中文名；不认识的动作沿用"需求评审已更新"。 */
export function auditActionName(action: string) {
  return auditNames[action] || '需求评审已更新'
}

export function isAuditWarning(action: string) {
  return auditWarnings.has(action)
}

/** 已处理的单元数：规则任务没有单元（总数为 0），不显示这一段。 */
function unitsDone(event: Record<string, unknown>): string {
  const total = countOf(event.units_total)
  return total > 0 ? ` · 已处理 ${countOf(event.units_done)} / ${total} 单元` : ''
}

/** 符合性建议任务和检索重排任务（它们的 units_total 是计划的模型调用上限，不是单元）。 */
const isModelJob = (event: Record<string, unknown>) => event.job_type === 'compliance' || event.job_type === 'rerank'

/** 任务事件的审计摘要开头写哪一类任务：符合性建议、检索重排；抽取任务写它的模式。 */
function jobKind(event: Record<string, unknown>): string {
  if (event.job_type === 'compliance') return '符合性建议'
  if (event.job_type === 'rerank') return '检索重排'
  const mode = textOf(event.mode)
  return modeNames[mode] || mode
}

// 接受符合性建议时人工覆盖的字段：detail 的 overrides 是 {字段: [模型值, 人工值]}。状态写成中文名，列表写条数，空值写"（空）"。
const OVERRIDE_LABELS: Record<string, string> = { status: '建议状态', deviation: '偏差', clarifications: '澄清问题', assumptions: '假设' }
const overrideValue = (field: string, value: unknown) => {
  if (Array.isArray(value)) return `${value.length} 项`
  const text = textOf(value)
  if (field === 'status') return statusLabels[text] || text || '（空）'
  return text || '（空）'
}

function overridesText(value: unknown): string {
  const overrides = objectOf(value)
  if (!overrides) return ''
  const parts = Object.entries(overrides).map(([field, change]) => {
    const pair = Array.isArray(change) && change.length === 2 ? change as [unknown, unknown] : null
    return `${OVERRIDE_LABELS[field] || field}：${pair ? `${overrideValue(field, pair[0])} → ${overrideValue(field, pair[1])}` : overrideValue(field, change)}`
  })
  return parts.length ? `人工修改 ${parts.length} 项：${parts.join('；')}` : ''
}

export function shortId(id: string) {
  return id.split('-')[0].toUpperCase()
}

/** 证据引用写成短的说明：证据条目（evidence:<id>）写"证据 编号"，历史需求（requirement:<id>）写"历史需求 REQ-编号"，与界面上需求的编号同一种写法；别的写法原样显示。 */
export function evidenceRefLabel(ref: string): string {
  const [kind, id] = ref.split(':')
  if (!id) return ref
  return kind === 'evidence' ? `证据 ${shortId(id)}` : kind === 'requirement' ? `历史需求 REQ-${shortId(id)}` : ref
}

export function formatBytes(size: number) {
  return size < 1024 ? `${size} B` : `${(size / 1024).toFixed(1)} KB`
}

export function formatTime(value: string) {
  return new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }).format(new Date(value))
}

export function formatAuditDetail(action: string, detail: string) {
  if (action === 'extraction_run') {
    try {
      const run = JSON.parse(detail) as Record<string, number | string | null>
      return `模式 ${run.mode}${run.model ? ` · ${run.model}` : ''} · 新增 ${run.created} 条 · LLM 通过 ${run.llm_accepted} · 拒收 ${run.llm_rejected} · 需复核 ${run.needs_review}`
    } catch { return detail }
  }
  if (action === 'analysis_job_created') {
    const event = parseDetail(detail)
    if (!event) return detail
    const model = textOf(event.model)
    const retry = textOf(event.retry_of_job_id)
    // 带 retry_of_job_id 的任务不是自动降级：它是使用者在上一任务结束后自己选的通道，这里要把这件事写出来。
    // 勾了 LLM 重排是使用者多选的一次模型调用（审计 detail 里 rerank 为真），也写出来。
    const rerank = event.job_type === 'compliance' && event.rerank === true ? '（启用 LLM 重排）' : ''
    return `${jobKind(event)}${rerank} · ${model ? `模型 ${model}` : '无模型参与'}${retry ? ` · 用户在任务 ${shortId(retry)} 结束后显式选择` : ''}`
  }
  if (action === 'analysis_job_failed') {
    const event = parseDetail(detail)
    if (!event) return detail
    const code = textOf(event.error_code)
    // 符合性与重排任务的 units_total 是计划的调用上限，不是单元：写已经返回的模型调用次数。
    return `${jobKind(event)} · ${jobErrorNames[code] || code}${isModelJob(event) ? (Number.isFinite(event.llm_calls) ? ` · 模型调用 ${countOf(event.llm_calls)} 次` : '') : unitsDone(event)}`
  }
  if (action === 'analysis_job_cancelled') {
    const event = parseDetail(detail)
    if (!event) return detail
    // 符合性与重排任务的 units_total 是计划的调用上限，不是单元：写已经返回的模型调用次数，不写"已处理 x / y 单元"。
    return `用户取消${isModelJob(event) ? (Number.isFinite(event.llm_calls) ? ` · 模型调用 ${countOf(event.llm_calls)} 次` : '') : unitsDone(event)}`
  }
  if (action === 'analysis_job_interrupted') return '服务重启时被中断、未自动续跑（可以重试）'
  if (action === 'evidence_created' || action === 'evidence_revoked') {
    const event = parseDetail(detail)
    if (!event) return detail
    const title = textOf(event.title).trim()
    const what = `${evidenceKindLabel(textOf(event.kind))}${title ? `「${title}」` : ''}`
    if (action === 'evidence_created') return `${what}已录入`
    const reason = textOf(event.reason).trim()
    return `${what}已撤销${reason ? ` · 原因：${reason}` : ''}`
  }
  if (action === 'compliance_suggestion_generated') {
    const event = parseDetail(detail)
    if (!event) return detail
    const gate: Record<string, string> = { accepted: '通过校验门 C', rejected: '被校验门 C 拒收', unknown_no_evidence: '没有可用证据，未调用模型' }
    const validation = textOf(event.validation_status)
    const model = textOf(event.model)
    return `符合性 ${statusLabels[textOf(event.status)] || textOf(event.status)} · ${gate[validation] || validation}${model ? ` · 模型 ${model}` : ''}`
  }
  if (action === 'compliance_suggestion_accepted') {
    const event = parseDetail(detail)
    if (!event) return detail
    const note = textOf(event.note).trim()
    const superseded = Array.isArray(event.superseded) ? event.superseded.length : 0
    // 审计里同时留着模型的原值和人工值：摘要写出人工改了哪几项（改之前 → 改之后）。
    return [
      `符合性 ${statusLabels[textOf(event.status)] || textOf(event.status)}`,
      overridesText(event.overrides),
      event.cleared_review ? '已复核，清除标记' : '',
      superseded ? `取代了此前已接受的 ${superseded} 条建议` : '',
      note ? `备注：${note}` : '',
    ].filter(Boolean).join(' · ')
  }
  if (action === 'compliance_suggestion_rejected') {
    const event = parseDetail(detail)
    if (!event) return detail
    return `建议已驳回 · 原因：${textOf(event.reason) || '（没有记录原因）'}`
  }
  if (action === 'compliance_suggestion_invalidated') {
    const event = parseDetail(detail)
    if (!event) return detail
    const reason = textOf(event.reason).trim()
    // 审计里记着是这条建议引用的哪几条证据不能用了（evidence_refs）：写出来，与卡片上标出的那几条对得上。
    const refs = Array.isArray(event.evidence_refs) ? event.evidence_refs.filter((ref): ref is string => typeof ref === 'string' && ref !== '') : []
    return `所依赖的证据已失效${reason ? ` · 原因：${reason}` : ''}${refs.length ? ` · 证据：${refs.map(evidenceRefLabel).join('、')}` : ''}`
  }
  if (action === 'candidate_edited') {
    // detail 是 {"<字段名>": [旧值, 新值], …}：逐项写出改动，整段文字只说"已修改"。
    const changes = parseDetail(detail)
    if (!changes) return detail
    const parts = Object.entries(changes).map(([field, value]) => {
      const pair = Array.isArray(value) && value.length === 2 ? value as [unknown, unknown] : null
      return `${CHANGE_LABELS[field] || field}：${pair ? formatChange(field, pair) : String(value)}`
    })
    return `已人工修改 ${parts.length} 项：${parts.join(' · ')}`
  }
  if (action === 'candidate_accepted') {
    const event = parseDetail(detail)
    if (!event) return detail
    const note = textOf(event.note).trim()
    return `候选已接受，进入评审${event.from === 'rejected' ? '（此前被驳回）' : ''}${note ? ` · 备注：${note}` : ''}`
  }
  if (action === 'candidate_rejected') {
    const event = parseDetail(detail)
    if (!event) return detail
    return `候选已驳回 · 原因：${textOf(event.reason) || '（没有记录原因）'}`
  }
  if (action !== 'requirement_updated') return detail
  try {
    const changes = JSON.parse(detail) as Record<string, unknown>
    const parts = Object.entries(changes).filter(([key]) => key !== 'cleared_review' && key !== 'superseded_suggestions').map(([key, value]) => `${changeLabels[key] || key}：${statusLabels[String(value)] || String(value)}`)
    if ('cleared_review' in changes) parts.push('已复核，清除标记')
    // 人工把符合性改成不同的值时，这条需求已接受的符合性建议随之被取代；审计里记着它们的 id，摘要只写条数。
    const superseded = Array.isArray(changes.superseded_suggestions) ? changes.superseded_suggestions.length : 0
    if (superseded) parts.push(`取代了 ${superseded} 条已接受的符合性建议`)
    return parts.join(' · ')
  } catch { return detail }
}
