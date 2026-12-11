import type { AnalysisDiffItem, AnalysisDiffKind, CandidateParameter, CandidatePatch, DiffSummary, ExtractionRun, Requirement, StandardRef } from '../types'

// 候选字段与重跑差异的纯逻辑。不导入 format.ts：那边要用这里的字段中文名，反过来导入会成环。

/** 候选字段的中文名。重跑差异的 changes 和人工修改的审计 detail（candidate_edited）用的都是这些接口字段名。 */
export const CHANGE_LABELS: Record<string, string> = {
  normalized_text: '规范化需求', category: '需求分类', discipline: '专业', mandatory: '强制义务', modality: '强制表达',
  risk: '风险等级', risk_type: '风险类型', risk_reason: '风险理由', parameters: '参数', standards: '标准引用',
}

export const DIFF_KIND_LABELS: Record<AnalysisDiffKind, string> = { added: '新增', removed: '移除', modified: '标签变化', reworded: '仅表述变化' }

/** 差异在界面上的分组顺序。接口的 items 已经按它排好；这里再按它归组，组内保持接口给的写入顺序。 */
export const DIFF_KIND_ORDER: AnalysisDiffKind[] = ['added', 'removed', 'modified', 'reworded']

/** 风险等级取值的中文名，与 RiskBadge 一致；修改表单的风险下拉用它做选项文字。 */
export const RISK_LABELS: Record<string, string> = { high: '高风险', medium: '需关注', low: '一般' }

/** 修改候选的表单：候选字段的可编辑形态，空值一律用空串，提交时再由 candidateChanges 换回接口的写法。 */
export interface CandidateForm {
  normalized_text: string
  category: string
  discipline: string
  mandatory: boolean
  modality: string
  risk: string
  risk_type: string
  risk_reason: string
  parameters: CandidateParameter[]
  standards: StandardRef[]
}

export function candidateFormOf(item: Requirement): CandidateForm {
  return {
    normalized_text: item.normalized_text, category: item.category || '', discipline: item.discipline || '', mandatory: item.mandatory,
    modality: item.modality || '', risk: item.risk, risk_type: item.risk_type || '', risk_reason: item.risk_reason || '',
    parameters: item.parameters, standards: item.standards,
  }
}

/** 空串、纯空白和 null 看作同一个值：接口里可选的文本字段用 null 表示"没有"。 */
const optionalText = (value: unknown): string | null => (typeof value === 'string' && value.trim() ? value.trim() : null)

/** 参数和标准按规范化后的 JSON 比较：数组的顺序有意义（一行一个），对象里的键顺序没有意义。 */
function normalizedList(value: unknown): unknown[] {
  if (!Array.isArray(value)) return []
  return value.map(entry => {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return entry
    return Object.fromEntries(Object.entries(entry).sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0)))
  })
}
const sameList = (left: unknown, right: unknown) => JSON.stringify(normalizedList(left)) === JSON.stringify(normalizedList(right))

const yesNo = (value: unknown) => (value ? '是' : '否')

const shown = (value: unknown) => {
  if (value == null || value === '') return '—'
  return RISK_LABELS[String(value)] || String(value)
}

// 比较符只可能是归一后的七个取值之一；range 是代码，写成中文，六个符号照原样显示。
const COMPARATOR_LABELS: Record<string, string> = { range: '范围' }

/** 参数的一行：名称：值 单位（比较符 · 容差）。比较符和容差有哪个写哪个，都没有就不带括号。 */
export function formatParameter(parameter: CandidateParameter): string {
  const extras = [parameter.comparator ? COMPARATOR_LABELS[parameter.comparator] || parameter.comparator : '', parameter.tolerance || ''].filter(Boolean).join(' · ')
  return `${parameter.name}：${parameter.value}${parameter.unit ? ` ${parameter.unit}` : ''}${extras ? `（${extras}）` : ''}`
}

/**
 * 表单里真正改动的候选字段；没有改动时返回 null。
 * - 规范化需求去掉首尾空白后再比；
 * - 强制表达、风险理由把空串和 null 看作相同；
 * - 取消"强制义务"时强制表达一并清空（不强制时这一项不可填）。
 * 返回的对象只含改动的字段：与现值相同的字段后端本来就会忽略，不带上去也就不会被当成"人工修改"。
 */
export function candidateChanges(item: Requirement, form: CandidateForm): CandidatePatch | null {
  const patch: CandidatePatch = {}
  const text = form.normalized_text.trim()
  if (text !== item.normalized_text) patch.normalized_text = text
  if (form.category !== item.category) patch.category = form.category
  if (form.discipline !== item.discipline) patch.discipline = form.discipline
  if (Boolean(form.mandatory) !== item.mandatory) patch.mandatory = Boolean(form.mandatory)
  const modality = form.mandatory ? optionalText(form.modality) : item.mandatory ? null : optionalText(item.modality)
  if (modality !== optionalText(item.modality)) patch.modality = modality
  if (form.risk !== item.risk) patch.risk = form.risk
  if (form.risk_type !== (item.risk_type || '')) patch.risk_type = form.risk_type
  const reason = optionalText(form.risk_reason)
  if (reason !== optionalText(item.risk_reason)) patch.risk_reason = reason
  if (!sameList(item.parameters, form.parameters)) patch.parameters = form.parameters
  if (!sameList(item.standards, form.standards)) patch.standards = form.standards
  return Object.keys(patch).length ? patch : null
}

/** 一个字段从旧值到新值的写法。规范化需求和风险理由只说"已修改"，不把整段原文塞进一行摘要。 */
export function formatChange(field: string, change: readonly [unknown, unknown]): string {
  const [before, after] = change
  if (field === 'normalized_text' || field === 'risk_reason') return '已修改'
  if (field === 'mandatory') return `${yesNo(before)} → ${yesNo(after)}`
  if (field === 'parameters' || field === 'standards') return `${normalizedList(before).length} 项 → ${normalizedList(after).length} 项`
  return `${shown(before)} → ${shown(after)}`
}

/**
 * 可以拿来对比的两次运行：最近两次都完成了的（runs 按接口的顺序，新的在前）。不足两次时返回 null。
 * 只有完成的运行才有通过校验的输出。旧库里可能留着失败的运行记录，把它算作一次运行，就会把基线的全部输出当成"移除"，
 * 所以界面自己指明这两次运行，不依赖接口的默认选择。
 */
export function comparableRunIds(runs: readonly Pick<ExtractionRun, 'id' | 'status'>[]): { base_run_id: string; target_run_id: string } | null {
  const completed = runs.filter(run => run.status === 'completed')
  return completed.length >= 2 ? { target_run_id: completed[0].id, base_run_id: completed[1].id } : null
}

export interface DiffGroup {
  kind: AnalysisDiffKind
  label: string
  items: AnalysisDiffItem[]
}

/** 按新增、移除、标签变化、仅表述变化归组，只返回有条目的组。 */
export function groupDiff(items: AnalysisDiffItem[]): DiffGroup[] {
  return DIFF_KIND_ORDER
    .map(kind => ({ kind, label: DIFF_KIND_LABELS[kind], items: items.filter(item => item.kind === kind) }))
    .filter(group => group.items.length > 0)
}

/** 差异的一行汇总："新增 1 · 移除 1 · 标签变化 1 · 仅表述变化 1（另有 1 条未变）"。为 0 的类别不列出，未变的只给条数。 */
export function diffHeadline(summary: DiffSummary): string {
  const parts = DIFF_KIND_ORDER.filter(kind => summary[kind] > 0).map(kind => `${DIFF_KIND_LABELS[kind]} ${summary[kind]}`)
  const unchanged = summary.unchanged > 0 ? `（另有 ${summary.unchanged} 条未变）` : ''
  return parts.length ? `${parts.join(' · ')}${unchanged}` : `没有差异${unchanged}`
}
