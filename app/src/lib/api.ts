import type { DashboardData, DocumentDetail, DocumentSummary, EmbeddingInfo, ModuleInfo, Requirement, SearchResponse } from '../types'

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

export const api = {
  dashboard: () => request<DashboardData>('/api/dashboard'),
  modules: () => request<{ modules: ModuleInfo[] }>('/api/modules'),
  documents: () => request<{ items: DocumentSummary[] }>('/api/documents'),
  document: (id: string) => request<DocumentDetail>(`/api/documents/${id}`),
  upload: (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return request<{ id: string; name: string; requirement_count: number }>('/api/documents', { method: 'POST', body: form })
  },
  deleteDocument: (id: string) => request<{ deleted: boolean }>(`/api/documents/${id}`, { method: 'DELETE' }),
  requirements: (params: { query?: string; status?: string; discipline?: string }) => {
    const query = new URLSearchParams(Object.entries(params).filter(([, value]) => Boolean(value)) as [string, string][])
    return request<{ items: Requirement[]; total: number }>(`/api/requirements?${query}`)
  },
  updateRequirement: (id: string, patch: Partial<Pick<Requirement, 'compliance_status' | 'workflow_state' | 'owner' | 'review_note'>>) =>
    request<{ requirement: Requirement }>(`/api/requirements/${id}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch),
    }),
  search: (query: string, mode: 'hybrid' | 'lexical' | 'semantic') => request<SearchResponse>('/api/search', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ query, mode, limit: 12 }),
  }),
  embedding: () => request<EmbeddingInfo>('/api/settings/embedding'),
  testEmbedding: () => request<{ ok: boolean; provider: string; model: string; dimension: number; elapsed_ms: number; sample: number[] }>('/api/settings/embedding/test', { method: 'POST' }),
  reindex: () => request<{ ok: boolean; count: number; provider: string; model: string; dimension: number; elapsed_ms: number }>('/api/settings/embedding/reindex', { method: 'POST' }),
}
