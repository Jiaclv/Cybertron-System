import type { AnalysisJob, ComplianceJobResult, ComplianceSuggestion, ComplianceStatus, ComplianceValidation, RerankedHit, RerankJobResult, RerankStatus, RetrievalCandidate, RetrievalSnapshot, SearchHit, SuggestionAcceptBody, SuggestionDecision } from '../types'
import { isTerminal } from './jobStatus'

// 证据模型与符合性建议的纯逻辑：中文名、门 C 原因的写法、重排结果的合并、任务结果的收窄。
// 不导入 format.ts：那边审计摘要要用这里的证据类型中文名，反过来导入会成环。

export const EVIDENCE_KIND_LABELS: Record<string, string> = {
  historical_requirement: '历史需求', product_data: '产品资料', standard_clause: '标准条目', price: '价格',
  delivery: '交期', regulation: '法规', performance: '性能', product_version: '产品版本',
}

/** 证据类型的中文名；不认识的类型原样显示。 */
export const evidenceKindLabel = (kind: string) => EVIDENCE_KIND_LABELS[kind] || kind

/** 门 C 的三个原因码在界面上的说法；原因本身写成"原因码: 详情"，见 validationErrorText。 */
export const COMPLIANCE_ERROR_LABELS: Record<string, string> = {
  evidence_ref_unknown: '引用了候选之外的证据 ID',
  evidence_not_applicable: '引用了不适用的证据',
  status_without_evidence: '没有证据引用却给出符合性结论',
}

export const DECISION_LABELS: Record<SuggestionDecision, string> = { pending: '待处理', accepted: '已接受', rejected: '已驳回', superseded: '已取代' }

/** 符合性任务在"进行中"里依次经过的阶段（只用于显示）。 */
export const COMPLIANCE_STAGE_LABELS: Record<string, string> = { retrieving: '正在检索证据', reranking: '模型重排中', suggesting: '模型生成建议中' }

export const RERANK_STATUS_LABELS: Record<RerankStatus, string> = { applied: 'LLM 重排已应用', rejected: 'LLM 重排已拒收', skipped: '未启用 LLM 重排' }

/** 接口约定是数组、但直接改库可能留下 null 的字段：不是数组就当作空的，渲染不跟着崩。 */
export function listOf<T>(value: T[] | null | undefined): T[] {
  return Array.isArray(value) ? value : []
}

/** 门 C 的一条原因（"原因码: 详情"）写成人能读的一句话：原因码换成中文说法，详情跟在后面。不认识的原因码原样显示。 */
export function validationErrorText(error: string): string {
  const separator = error.search(/[:：]/)
  if (separator < 0) return COMPLIANCE_ERROR_LABELS[error] || error
  const label = COMPLIANCE_ERROR_LABELS[error.slice(0, separator)]
  if (!label) return error
  const detail = error.slice(separator + 1).trim()
  return detail ? `${label}：${detail}` : label
}

/** 适用范围写成"键：值 · 键：值"；没有适用范围（空对象、null 或者不是对象）时是 —。 */
export function formatScope(scope: unknown): string {
  if (!scope || typeof scope !== 'object' || Array.isArray(scope)) return '—'
  const parts = Object.entries(scope as Record<string, unknown>).map(([key, value]) => `${key}：${value == null ? '' : String(value)}`)
  return parts.length ? parts.join(' · ') : '—'
}

/**
 * 候选的生效、失效日期。证据条目是 YYYY-MM-DD，原样显示；已批准的历史需求的生效日期是批准时间
 * （后端给的是带时区的 ISO 时间戳，例如 2026-12-11T04:47:13.468624+00:00），换算成本地时间、写到分钟。
 * 没有日期是 —；不是能识别的时间就原样显示，不猜。
 */
export function dateText(value: string | null | undefined): string {
  if (!value) return '—'
  if (value.length <= 10) return value
  const stamp = new Date(value)
  if (Number.isNaN(stamp.getTime())) return value
  const pad = (part: number) => String(part).padStart(2, '0')
  return `${stamp.getFullYear()}-${pad(stamp.getMonth() + 1)}-${pad(stamp.getDate())} ${pad(stamp.getHours())}:${pad(stamp.getMinutes())}`
}

/** 一条证据能不能作为依据：适用写"可用"，不适用写"不适用："加后端给的原因（原因不在这里推算）。 */
export function applicabilityText(candidate: Pick<RetrievalCandidate, 'applicable' | 'inapplicable_reason'>): string {
  if (candidate.applicable) return '可用'
  const reason = candidate.inapplicable_reason?.trim()
  return reason ? `不适用：${reason}` : '不适用'
}

/**
 * 接口按读取这一刻给出的"被引用的证据里已不能作为依据的"（ComplianceSuggestion.unusable_evidence），写成 引用 → 原因。
 * 快照里的 applicable 是生成那一刻的判断，落库后不再变；证据之后被撤销、过了失效日期，或者需求的类别被改了，只能从这里知道。
 * 字段缺失或者形状不对时当作空：这样的建议按生成时的状态显示，判断不在界面这边重做。
 */
export function unusableOf(suggestion: Pick<ComplianceSuggestion, 'unusable_evidence'>): Map<string, string> {
  const raw: unknown = suggestion.unusable_evidence
  const unusable = new Map<string, string>()
  for (const entry of Array.isArray(raw) ? raw : []) {
    if (!entry || typeof entry !== 'object') continue
    const { ref, reason } = entry as { ref?: unknown; reason?: unknown }
    if (typeof ref !== 'string' || !ref) continue
    unusable.set(ref, typeof reason === 'string' && reason ? reason : '此刻已不能作为依据')
  }
  return unusable
}

/** 证据列表标题里的条数。被引用的证据里有此刻已不能作为依据的，就写明"可用"是生成那一刻的判断、其中几条现在不能用了。 */
export function evidenceCountText(total: number, usable: number, unusable: number): string {
  return unusable > 0
    ? `检索到的证据（${total} 条，生成时 ${usable} 条可用，其中 ${unusable} 条现已不能作为依据）`
    : `检索到的证据（${total} 条，${usable} 条可用）`
}

/**
 * 证据"适用性"一栏：快照里是生成那一刻的判断。接口说这条此刻已不能作为依据时（nowReason）接着写现在的原因，
 * 免得卡片上面写着"所依赖的证据已失效"、下面的证据还写着"可用"。
 */
export function applicabilityNow(candidate: Parameters<typeof applicabilityText>[0], nowReason: string | undefined): string {
  const then = applicabilityText(candidate)
  return nowReason === undefined ? then : `生成时${then}；现在：${nowReason}`
}

/**
 * 卡片上关于"被引用的证据此刻已不能作为依据"的说明；不受影响的建议返回空串。
 * 已经失效的建议有自己的一行（所依赖的证据已失效），这里不重复。待处理且通过门 C 的建议照模型给的结论接受会被后端拒绝（409），要写明出路；
 * 已接受的建议结论进了正式记录，它依赖的证据没有了要请人重新判断。被门 C 拒收、已驳回、已取代的建议不再影响任何结论，不写。
 */
export function staleEvidenceText(suggestion: Pick<ComplianceSuggestion, 'decision' | 'invalidated_at' | 'validation_status'>, unusable: number): string {
  if (unusable <= 0 || suggestion.invalidated_at) return ''
  const count = `${unusable} 条此刻已不能作为依据（证据列表里已标出）`
  if (suggestion.decision === 'pending') {
    return suggestion.validation_status === 'accepted' ? `所引用的证据里有 ${count}：照模型给的结论接受会被拒绝。可以把建议状态改成“待判断”后确认，或者重新生成建议。` : ''
  }
  return suggestion.decision === 'accepted' ? `这条结论引用的证据里有 ${count}，请重新判断符合性。` : ''
}

/** 证据列表的顺序：重排已应用时按重排名次（模型漏掉的排在后面，按融合名次），否则按融合名次。 */
export function orderedCandidates(snapshot: Pick<RetrievalSnapshot, 'candidates' | 'rerank_status'> | null | undefined): RetrievalCandidate[] {
  const reranked = snapshot?.rerank_status === 'applied'
  const key = (candidate: RetrievalCandidate) => {
    const rank = reranked ? candidate.rerank_rank : null
    return typeof rank === 'number' ? rank : Number.MAX_SAFE_INTEGER
  }
  // sort 是稳定的：都没有重排名次（或者没有启用重排）时保持快照里的融合顺序。
  return [...listOf(snapshot?.candidates)].sort((left, right) => key(left) - key(right) || left.fused_rank - right.fused_rank)
}

/**
 * 检索页的重排：重排已应用时按 rerank_rank 重排，入榜的每条带上适用性和说明；模型漏掉的候选按原顺序排在后面。
 * 重排被拒收或没有启用时原样返回原来的结果（后端保留融合排序，这里也不动）。
 */
export function mergeRerank(hits: SearchHit[], result: RerankJobResult): RerankedHit[] {
  if (result.rerank_status !== 'applied') return hits
  const remaining = new Map(hits.map(hit => [hit.requirement.id, hit] as const))
  const ranked: RerankedHit[] = []
  for (const entry of [...result.items].sort((left, right) => left.rerank_rank - right.rerank_rank)) {
    const hit = remaining.get(entry.requirement_id)
    if (!hit) continue
    ranked.push({ ...hit, rerank_rank: entry.rerank_rank, rerank_applicable: entry.applicable, rerank_reason: entry.reason })
    remaining.delete(entry.requirement_id)
  }
  return [...ranked, ...remaining.values()]
}

const record = (value: unknown): Record<string, unknown> | null => (value !== null && typeof value === 'object' && !Array.isArray(value)) ? value as Record<string, unknown> : null
const COMPLIANCE_STATUSES: readonly string[] = ['unknown', 'met', 'partial', 'gap']
const VALIDATION_STATUSES: readonly string[] = ['accepted', 'rejected', 'unknown_no_evidence']
const RERANK_STATUSES: readonly string[] = ['applied', 'rejected', 'skipped']

/** 符合性任务成功后的结果；任务对象上的 result 是几种任务共用的字段，形状不对（不是这种任务、还没有结果）时返回 null。 */
export function complianceResultOf(job: Pick<AnalysisJob, 'result'>): ComplianceJobResult | null {
  const value = record(job.result)
  if (!value || typeof value.suggestion_id !== 'string') return null
  if (!COMPLIANCE_STATUSES.includes(value.status as string) || !VALIDATION_STATUSES.includes(value.validation_status as string)) return null
  return { suggestion_id: value.suggestion_id, status: value.status as ComplianceStatus, validation_status: value.validation_status as ComplianceValidation }
}

/** 检索重排任务成功后的结果；形状不对（不是这种任务、还没有结果）时返回 null。 */
export function rerankResultOf(job: Pick<AnalysisJob, 'result'>): RerankJobResult | null {
  const value = record(job.result)
  if (!value || !RERANK_STATUSES.includes(value.rerank_status as string) || !Array.isArray(value.items)) return null
  const items: RerankJobResult['items'] = []
  for (const entry of value.items) {
    const item = record(entry)
    if (!item || typeof item.requirement_id !== 'string' || typeof item.rerank_rank !== 'number' || typeof item.applicable !== 'boolean') return null
    items.push({ requirement_id: item.requirement_id, rerank_rank: item.rerank_rank, applicable: item.applicable, reason: typeof item.reason === 'string' ? item.reason : null })
  }
  return { items, rerank_status: value.rerank_status as RerankStatus, rerank_error: typeof value.rerank_error === 'string' ? value.rerank_error : null }
}

/** 建议任务的状态文字。阶段只用于显示：进行中按阶段写正在做什么，已请求取消写"正在取消"。 */
export function complianceJobStatusLabel(job: Pick<AnalysisJob, 'status' | 'stage' | 'cancel_requested'>): string {
  if (!isTerminal(job.status) && job.cancel_requested) return '正在取消'
  switch (job.status) {
    case 'queued': return '排队中'
    case 'running': return (job.stage && COMPLIANCE_STAGE_LABELS[job.stage]) || '进行中'
    case 'validating': return '校验并写入'
    case 'needs_review': return '分析完成'
    case 'failed': return '分析失败'
    case 'cancelled': return '已取消'
    case 'interrupted': return '已中断'
    default: return job.status
  }
}

/** 建议的决定在卡片上的写法：已接受带备注，已驳回带原因，其余是决定本身的中文名。 */
export function decisionText(suggestion: Pick<ComplianceSuggestion, 'decision' | 'decision_note'>): string {
  if (suggestion.decision === 'accepted') return suggestion.decision_note ? `已接受 · 备注：${suggestion.decision_note}` : '已接受'
  if (suggestion.decision === 'rejected') return suggestion.decision_note ? `已驳回 · 原因：${suggestion.decision_note}` : '已驳回'
  return DECISION_LABELS[suggestion.decision] || suggestion.decision
}

/** 接受表单：备注、生效的状态、偏差；澄清问题和假设在表单里是一行一条。 */
export interface AcceptForm {
  note: string
  status: ComplianceStatus
  deviation: string
  clarifications: string
  assumptions: string
}

/** 一行一条的列表：去掉首尾空白和空行。 */
export const linesOf = (text: string) => text.split(/\r?\n/).map(line => line.trim()).filter(Boolean)

/** 打开接受表单时的初值：备注留空，其余取建议上的值（状态就是建议的状态）。 */
export function acceptFormOf(suggestion: Pick<ComplianceSuggestion, 'status' | 'deviation' | 'clarifications' | 'assumptions'>): AcceptForm {
  return {
    note: '', status: suggestion.status, deviation: suggestion.deviation || '',
    clarifications: listOf(suggestion.clarifications).filter(item => typeof item === 'string').join('\n'),
    assumptions: listOf(suggestion.assumptions).filter(item => typeof item === 'string').join('\n'),
  }
}

/**
 * 接受表单里真正改了的字段。接口是"带了就覆盖"：没改的不带，后端保留模型的原值，审计里也就只记下人工改过的项。
 * 清空一项（删掉全部假设、清掉偏差）算改动，会带上空值。
 */
export function acceptOverrides(suggestion: Pick<ComplianceSuggestion, 'status' | 'deviation' | 'clarifications' | 'assumptions'>, form: AcceptForm): SuggestionAcceptBody {
  const body: SuggestionAcceptBody = {}
  const note = form.note.trim()
  if (note) body.note = note
  if (form.status !== suggestion.status) body.status = form.status
  const deviation = form.deviation.trim()
  if (deviation !== suggestion.deviation) body.deviation = deviation
  const clarifications = linesOf(form.clarifications)
  if (JSON.stringify(clarifications) !== JSON.stringify(listOf(suggestion.clarifications))) body.clarifications = clarifications
  const assumptions = linesOf(form.assumptions)
  if (JSON.stringify(assumptions) !== JSON.stringify(listOf(suggestion.assumptions))) body.assumptions = assumptions
  return body
}

/** 接受接口对列表的上限（后端超过就返回 422）：超过时写明原因，由调用方不让提交。 */
export function listIssue(label: string, items: string[]): string {
  if (items.length > 10) return `${label}最多 10 条（现在是 ${items.length} 条）。`
  if (items.some(item => item.length > 500)) return `${label}每条不超过 500 字。`
  return ''
}

/** explainWithoutModel 的调用方要做的三件事。抽屉是模态对话框，跳转之前必须先关掉它。 */
export interface ExplainHandlers {
  notify: (message: string) => void
  close: () => void
  navigate: (view: 'modules') => void
}

/**
 * 模型未配置或配置写错时，需要模型的操作（生成符合性建议、检索页的 LLM 重排）不去发那个注定被拒绝的请求：
 * 提示要配置或修正模型 → 关掉调用方自己（对话框） → 带人去"模块与接入"（那里写着真正的原因）。
 * 顺序不能变：对话框不先关掉，它会一直盖在模块页上。返回的就是提示的文字。
 */
export function explainWithoutModel(llmError: string, action: string, handlers: ExplainHandlers): string {
  const message = llmError
    ? `模型配置有误：请按模块与接入里显示的原因修正 .env 并重启后再${action}`
    : `未配置模型：请按模块与接入里的说明配置 .env 并重启后再${action}`
  handlers.notify(message)
  handlers.close()
  handlers.navigate('modules')
  return message
}
