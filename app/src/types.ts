export type ViewKey = 'overview' | 'requirements' | 'documents' | 'search' | 'modules'
export type ComplianceStatus = 'unknown' | 'met' | 'partial' | 'gap'
export type WorkflowState = 'pending' | 'in_review' | 'approved' | 'rejected'

export interface EmbeddingInfo {
  provider: string
  model: string
  dimension: number
  degraded: boolean
  indexed_requirements?: number
  api_key_configured?: boolean
  base_url?: string
  note?: string
}

export interface Requirement {
  id: string
  document_id: string
  document_name: string
  source_locator: string
  original_text: string
  normalized_text: string
  category: string
  discipline: string
  mandatory: boolean
  risk: 'high' | 'medium' | 'low'
  compliance_status: ComplianceStatus
  workflow_state: WorkflowState
  owner: string
  review_note: string
  revision: number
  extraction_method: string
}

export interface DocumentSummary {
  id: string
  name: string
  extension: string
  size: number
  sha256: string
  status: string
  page_count: number
  requirement_count: number
  created_at: string
  embedding_model: string
}

export interface DocumentDetail extends Omit<DocumentSummary, 'sha256'> {
  pages: { page: number; text: string }[]
  requirements: Requirement[]
}

export interface DashboardData {
  stats: { total: number; mandatory: number; approved: number; unknown: number; high_risk: number }
  documents: number
  disciplines: { name: string; value: number }[]
  statuses: { name: string; value: number }[]
  audits: { id: number; requirement_id: string | null; action: string; detail: string; created_at: string }[]
  embedding: EmbeddingInfo
}

export interface SearchHit {
  requirement: Requirement
  score: number
  lexical_rank: number | null
  semantic_rank: number | null
  match_mode: string
}

export interface SearchResponse {
  items: SearchHit[]
  query: string
  mode: 'hybrid' | 'lexical' | 'semantic'
  warning: string | null
  embedding: EmbeddingInfo
}

export interface ModuleInfo {
  key: string
  name: string
  state: 'active' | 'planned'
  implementation: string
  boundary: string
}
