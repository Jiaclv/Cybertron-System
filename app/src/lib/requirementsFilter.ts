import type { Requirement, RequirementSource } from '../types'

export interface RequirementFilters {
  query: string
  status: string
  discipline: string
  source: '' | RequirementSource
  onlyFlagged: boolean
  /** 默认不显示已驳回的候选；勾选之后才列出来。 */
  includeRejected?: boolean
}

export const PAGE_SIZE = 50

/** 需求矩阵的筛选谓词：关键词同时匹配原文、规范化需求和来源文档，其余条件为空即不过滤。 */
export function filterRequirements(items: Requirement[], filters: RequirementFilters): Requirement[] {
  const needle = filters.query.trim().toLowerCase()
  return items.filter(item => {
    const haystack = `${item.original_text} ${item.normalized_text} ${item.document_name}`.toLowerCase()
    return (!needle || haystack.includes(needle))
      && (!filters.status || item.compliance_status === filters.status)
      && (!filters.discipline || item.discipline === filters.discipline)
      && (!filters.source || item.source === filters.source)
      && (!filters.onlyFlagged || item.needs_review)
      && (filters.includeRejected || item.workflow_state !== 'rejected')
  })
}

/** 总览"优先复核"的队列：高风险且没有被驳回的需求。驳回是人的明确决定，被驳回的候选不再催促复核。 */
export function reviewQueue(items: Requirement[]): Requirement[] {
  return items.filter(item => item.risk === 'high' && item.workflow_state !== 'rejected')
}

export interface Page<T> {
  rows: T[]
  page: number
  pages: number
  total: number
  start: number
  end: number
}

/** 页码从 1 开始；越界或非法页码会被夹到有效范围，空列表也返回第 1 页（共 1 页）。 */
export function paginate<T>(items: T[], requestedPage: number, pageSize: number = PAGE_SIZE): Page<T> {
  const pages = Math.max(1, Math.ceil(items.length / pageSize))
  const page = Math.min(Math.max(1, Math.floor(requestedPage) || 1), pages)
  const start = (page - 1) * pageSize
  return { rows: items.slice(start, start + pageSize), page, pages, total: items.length, start, end: Math.min(start + pageSize, items.length) }
}

export function positionOf(items: Requirement[], currentId: string | null | undefined): { index: number; total: number } {
  return { index: Math.max(0, items.findIndex(item => item.id === currentId)), total: items.length }
}

/** 在列表里前后移动一条；到头就停在边界，当前项不在列表里时回到第一条。 */
export function stepRequirement(items: Requirement[], currentId: string | null | undefined, offset: 1 | -1): Requirement | null {
  if (!items.length) return null
  const index = items.findIndex(item => item.id === currentId)
  if (index < 0) return items[0]
  return items[Math.min(items.length - 1, Math.max(0, index + offset))]
}
