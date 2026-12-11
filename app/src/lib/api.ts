import type { AnalysisDiff, AnalysisJob, CandidatePatch, ComplianceSuggestion, DashboardData, DocumentBlock, DocumentDetail, DocumentSummary, EmbeddingInfo, EvidenceCreateBody, EvidenceItem, EvidenceKind, ExtractionRun, ExtractMode, LLMInfo, ModuleInfo, Requirement, RequirementDetail, SearchResponse, SearchWithRerankResponse, SuggestionAcceptBody, Taxonomy, UploadResult } from '../types'

/**
 * 出错响应的 detail 写成一句人能读的话。接口自己拒绝的请求带一段中文说明，原样返回；
 * 请求体没通过后端请求模型的校验时（422）detail 是数组，逐项写出位置和原因，而不是一个 [object Object]。
 */
export function errorDetail(body: unknown, status: number): string {
  const fallback = `请求失败（${status}）`
  if (!body || typeof body !== 'object' || Array.isArray(body) || !('detail' in body)) return fallback
  const detail = (body as { detail: unknown }).detail
  if (Array.isArray(detail)) {
    const parts = detail.map(item => {
      if (!item || typeof item !== 'object') return String(item)
      const { loc, msg } = item as { loc?: unknown; msg?: unknown }
      const where = Array.isArray(loc) ? loc.filter(part => part !== 'body').join('.') : ''
      return [where, typeof msg === 'string' ? msg : JSON.stringify(item)].filter(Boolean).join('：')
    })
    return parts.length ? `请求内容不合法：${parts.join('；')}` : fallback
  }
  if (typeof detail === 'string') return detail || fallback
  return JSON.stringify(detail) || fallback
}

/** 发出请求，同时交出响应体和状态码：重复提交返回 200 和已有的任务、带重排的检索返回 202，只有状态码能区分这些情况。 */
async function send<T = unknown>(url: string, init?: RequestInit): Promise<{ body: T; status: number }> {
  const response = await fetch(url, init)
  const text = await response.text()
  let body: unknown = null
  try { body = text ? JSON.parse(text) : null } catch { body = text }
  if (!response.ok) throw new Error(errorDetail(body, response.status))
  return { body: body as T, status: response.status }
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  return (await send(url, init)).body as T
}

const json = (value: unknown): RequestInit => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) })
/** 可选的查询参数：没给、空串和 false 都不带。 */
const queryString = (params: Record<string, string | boolean | undefined>) => new URLSearchParams(Object.entries(params).filter(([, value]) => value !== undefined && value !== '' && value !== false).map(([key, value]) => [key, String(value)] as [string, string])).toString()

/** PATCH /api/requirements/{id} 的请求体：评审字段和候选字段。后端拒绝没有在这里列出的字段（422），所以请求体只能从这个类型里取。 */
export type RequirementPatchBody = Partial<Pick<Requirement, 'compliance_status' | 'workflow_state' | 'owner' | 'review_note'>> & CandidatePatch & { clear_review?: boolean }

export const api = {
  dashboard: () => request<DashboardData>('/api/dashboard'),
  modules: () => request<{ modules: ModuleInfo[] }>('/api/modules'),
  documents: () => request<{ items: DocumentSummary[] }>('/api/documents'),
  document: (id: string) => request<DocumentDetail>(`/api/documents/${id}`),
  /** 上传只解析和入库，抽取由返回的任务在后台进行；模式由调用方明确给出，不交给后端的默认值。 */
  upload: (file: File, mode: ExtractMode) => {
    const form = new FormData()
    form.append('file', file)
    form.append('mode', mode)
    return request<UploadResult>('/api/documents', { method: 'POST', body: form })
  },
  deleteDocument: (id: string) => request<{ deleted: boolean }>(`/api/documents/${id}`, { method: 'DELETE' }),
  /** 创建分析任务。201 是新建；同一文档、同一模式已有进行中的任务时后端不新建，返回 200 和那个任务。 */
  createJob: async (payload: { document_id: string; mode: ExtractMode; retry_of_job_id?: string }): Promise<{ job: AnalysisJob; created: boolean }> => {
    const { body, status } = await send<AnalysisJob>('/api/analysis/jobs', json(payload))
    return { job: body, created: status === 201 }
  },
  job: (id: string) => request<AnalysisJob>(`/api/analysis/jobs/${id}`),
  /** 协作式取消：排队中的任务立即取消，进行中的任务要等下一个检查点，已结束的任务后端返回 409。 */
  cancelJob: (id: string) => request<AnalysisJob>(`/api/analysis/jobs/${id}/cancel`, { method: 'POST' }),
  runs: (id: string) => request<{ items: ExtractionRun[] }>(`/api/documents/${id}/runs`),
  blocks: (id: string) => request<{ parser_version: string; block_count: number; ocr_page_count: number; items: DocumentBlock[] }>(`/api/documents/${id}/blocks`),
  requirements: (params: { query?: string; status?: string; discipline?: string; needs_review?: boolean; source?: 'llm' | 'rules' }) => {
    const query = new URLSearchParams(Object.entries(params).filter(([, value]) => value !== undefined && value !== '' && value !== false).map(([key, value]) => [key, String(value)] as [string, string]))
    return request<{ items: Requirement[]; total: number }>(`/api/requirements?${query}`)
  },
  requirementDetail: (id: string) => request<RequirementDetail>(`/api/requirements/${id}`),
  updateRequirement: (id: string, patch: RequirementPatchBody) =>
    request<{ requirement: Requirement }>(`/api/requirements/${id}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch),
    }),
  /** 接受候选：需求进入"评审中"。请求体必须是 JSON 对象（没有备注时是 {}），不带请求体会被后端拒绝。备注只进审计。 */
  acceptCandidate: (id: string, note?: string) => request<{ requirement: Requirement }>(`/api/requirements/${id}/candidate/accept`, json(note?.trim() ? { note: note.trim() } : {})),
  /** 驳回候选：必须带原因，由后端写进审计。 */
  rejectCandidate: (id: string, reason: string) => request<{ requirement: Requirement }>(`/api/requirements/${id}/candidate/reject`, json({ reason })),
  /** 两次抽取运行输出的只读对比。两个参数都不传时，目标是最近一次运行，基线是它之前最近的一次。 */
  analysisDiff: (documentId: string, params: { base_run_id?: string; target_run_id?: string } = {}) => {
    const given = Object.entries(params).filter(([, value]) => value)
    const query = new URLSearchParams(given.map(([key, value]) => [key, String(value)] as [string, string]))
    return request<AnalysisDiff>(`/api/documents/${documentId}/analysis-diff${given.length ? `?${query}` : ''}`)
  },
  taxonomy: () => request<Taxonomy>('/api/taxonomy'),
  search: (query: string, mode: 'hybrid' | 'lexical' | 'semantic') => request<SearchResponse>('/api/search', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ query, mode, limit: 12 }),
  }),
  /** 带重排的检索：202 和未重排的结果先回来，重排由返回的 job_id 指向的任务在后台做。请求体显式带 rerank: true，不依赖后端的默认值。 */
  searchWithRerank: async (query: string, mode: 'hybrid' | 'lexical' | 'semantic'): Promise<SearchWithRerankResponse> => {
    const { body } = await send<SearchWithRerankResponse>('/api/search', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ query, mode, limit: 12, rerank: true }),
    })
    return body
  },
  // 证据条目：这一版没有录入界面，这几个调用给之后的界面和联调用。创建后不能修改，只能撤销。
  createEvidence: (body: EvidenceCreateBody) => request<EvidenceItem>('/api/evidence', json(body)),
  evidence: (params: { kind?: EvidenceKind; include_revoked?: boolean } = {}) => {
    const query = queryString({ kind: params.kind, include_revoked: params.include_revoked })
    return request<{ items: EvidenceItem[] }>(`/api/evidence${query ? `?${query}` : ''}`)
  },
  /** 撤销证据必须带原因；引用它的已接受建议会失效，对应的需求被打上"需复核"。 */
  revokeEvidence: (id: string, reason: string) => request<EvidenceItem>(`/api/evidence/${id}/revoke`, json({ reason })),
  complianceSuggestions: (requirementId: string) => request<{ items: ComplianceSuggestion[] }>(`/api/requirements/${requirementId}/compliance-suggestions`),
  /** 创建符合性建议任务。201 是新建；同一条需求、同一个重排选项已有进行中的任务时后端不新建，返回 200 和那个任务。 */
  createComplianceJob: async (requirementId: string, rerank: boolean): Promise<{ job: AnalysisJob; created: boolean }> => {
    const { body, status } = await send<AnalysisJob>(`/api/requirements/${requirementId}/compliance-suggestions`, json({ rerank }))
    return { job: body, created: status === 201 }
  },
  /** 接受符合性建议：需求的符合性改成生效的状态，修订版本加 1。调用方必须用返回的 requirement 刷新抽屉。 */
  acceptSuggestion: (requirementId: string, suggestionId: string, body: SuggestionAcceptBody) =>
    request<{ requirement: Requirement; suggestion: ComplianceSuggestion }>(`/api/requirements/${requirementId}/suggestions/${suggestionId}/accept`, json(body)),
  /** 驳回符合性建议：必须带原因，只改建议的决定；需求与修订版本不变。 */
  rejectSuggestion: (requirementId: string, suggestionId: string, reason: string) =>
    request<{ requirement: Requirement; suggestion: ComplianceSuggestion }>(`/api/requirements/${requirementId}/suggestions/${suggestionId}/reject`, json({ reason })),
  embedding: () => request<EmbeddingInfo>('/api/settings/embedding'),
  testEmbedding: () => request<{ ok: boolean; provider: string; model: string; dimension: number; elapsed_ms: number; sample: number[] }>('/api/settings/embedding/test', { method: 'POST' }),
  /** 重建全部需求与未撤销证据条目的向量，在一个事务里原子替换。count 是需求数，evidence_count 是证据条目数。 */
  reindex: () => request<{ ok: boolean; count: number; evidence_count: number; provider: string; model: string; dimension: number; elapsed_ms: number }>('/api/settings/embedding/reindex', { method: 'POST' }),
  llm: () => request<LLMInfo>('/api/settings/llm'),
  testLlm: () => request<{ ok: boolean; provider: string; model: string; elapsed_ms: number; reply: string; prompt_tokens: number; completion_tokens: number }>('/api/settings/llm/test', { method: 'POST' }),
}
