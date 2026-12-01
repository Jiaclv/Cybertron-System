import type { DashboardData, DocumentBlock, DocumentDetail, DocumentSummary, EmbeddingInfo, ExtractionRun, ExtractMode, LLMInfo, ModuleInfo, Requirement, RequirementDetail, RunStats, SearchResponse, UploadResult } from '../types'

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init)
  const text = await response.text()
  let body: unknown = null
  try { body = text ? JSON.parse(text) : null } catch { body = text }
  if (!response.ok) {
    const detail = typeof body === 'object' && body && 'detail' in body ? String(body.detail) : `请求失败（${response.status}）`
    throw new Error(detail)
  }
  return body as T
}

const json = (value: unknown): RequestInit => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) })

export const api = {
  dashboard: () => request<DashboardData>('/api/dashboard'),
  modules: () => request<{ modules: ModuleInfo[] }>('/api/modules'),
  documents: () => request<{ items: DocumentSummary[] }>('/api/documents'),
  document: (id: string) => request<DocumentDetail>(`/api/documents/${id}`),
  upload: (file: File, mode?: ExtractMode) => {
    const form = new FormData()
    form.append('file', file)
    if (mode) form.append('mode', mode)
    return request<UploadResult>('/api/documents', { method: 'POST', body: form })
  },
  deleteDocument: (id: string) => request<{ deleted: boolean }>(`/api/documents/${id}`, { method: 'DELETE' }),
  extract: (id: string, mode: ExtractMode) => request<{ run_id: string; mode: ExtractMode; status: string; error?: string; requirements_created: number; stats: RunStats }>(`/api/documents/${id}/extract`, json({ mode })),
  runs: (id: string) => request<{ items: ExtractionRun[] }>(`/api/documents/${id}/runs`),
  blocks: (id: string) => request<{ parser_version: string; block_count: number; ocr_page_count: number; items: DocumentBlock[] }>(`/api/documents/${id}/blocks`),
  requirements: (params: { query?: string; status?: string; discipline?: string; needs_review?: boolean; source?: 'llm' | 'rules' }) => {
    const query = new URLSearchParams(Object.entries(params).filter(([, value]) => value !== undefined && value !== '' && value !== false).map(([key, value]) => [key, String(value)] as [string, string]))
    return request<{ items: Requirement[]; total: number }>(`/api/requirements?${query}`)
  },
  requirementDetail: (id: string) => request<RequirementDetail>(`/api/requirements/${id}`),
  updateRequirement: (id: string, patch: Partial<Pick<Requirement, 'compliance_status' | 'workflow_state' | 'owner' | 'review_note'>> & { clear_review?: boolean }) =>
    request<{ requirement: Requirement }>(`/api/requirements/${id}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch),
    }),
  search: (query: string, mode: 'hybrid' | 'lexical' | 'semantic') => request<SearchResponse>('/api/search', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ query, mode, limit: 12 }),
  }),
  embedding: () => request<EmbeddingInfo>('/api/settings/embedding'),
  testEmbedding: () => request<{ ok: boolean; provider: string; model: string; dimension: number; elapsed_ms: number; sample: number[] }>('/api/settings/embedding/test', { method: 'POST' }),
  reindex: () => request<{ ok: boolean; count: number; provider: string; model: string; dimension: number; elapsed_ms: number }>('/api/settings/embedding/reindex', { method: 'POST' }),
  llm: () => request<LLMInfo>('/api/settings/llm'),
  testLlm: () => request<{ ok: boolean; provider: string; model: string; elapsed_ms: number; reply: string; prompt_tokens: number; completion_tokens: number }>('/api/settings/llm/test', { method: 'POST' }),
}
