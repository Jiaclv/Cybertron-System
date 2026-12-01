export type ViewKey = 'overview' | 'requirements' | 'documents' | 'search' | 'modules'
export type ComplianceStatus = 'unknown' | 'met' | 'partial' | 'gap'
export type WorkflowState = 'pending' | 'in_review' | 'approved' | 'rejected'
export type ExtractMode = 'rules' | 'llm' | 'hybrid'
export type RequirementSource = 'rules' | 'llm'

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

export interface LLMInfo {
  configured: boolean
  provider: string | null
  model: string | null
  base_url?: string
  api_key_configured?: boolean
  json_mode?: string
  max_tokens?: number
  note?: string
  error?: string
  default_mode?: ExtractMode
  unit_chars?: number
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
  page: number | null
  block_ids: string[]
  source: RequirementSource
  needs_review: boolean
  review_reason: string | null
  modality: string | null
  risk_type: string | null
  risk_reason: string | null
  confidence: number | null
  model: string | null
  prompt_version: string | null
}

export interface RunStats {
  blocks: number
  eligible_blocks: number
  verdicts: Record<string, number>
  units: number
  units_skipped?: number
  llm_calls: number
  llm_accepted: number
  llm_rejected: number
  rejected_by_reason: Record<string, number>
  rule_candidates: number
  rule_hit_blocks: number
  rule_hits_uncovered_blocks: string[]
  rule_candidates_added: number
  rule_hits_ignored: number
  requirements_created: number
  duplicates_existing: number
  needs_review: number
  needs_review_flagged_existing?: number
  prompt_tokens: number
  completion_tokens: number
  elapsed_ms: number
  warnings: string[]
}

export interface ExtractionRun {
  id: string
  document_id: string
  mode: ExtractMode
  status: 'completed' | 'failed'
  llm_configured: boolean
  model: string | null
  prompt_version: string | null
  parser_version: string | null
  taxonomy_version: string | null
  error: string | null
  created_at: string
  stats: RunStats
}

export interface SourceBlock {
  id: string
  page: number | null
  idx: number
  kind: string
  text: string
}

export interface DocumentBlock extends SourceBlock {
  level: number | null
  bbox: number[] | null
  table: { rows: string[][] } | null
  needs_ocr: boolean
  page_estimated: boolean
}

export interface Suggestion {
  id: string
  run_id: string
  source: RequirementSource
  block_ids: string[]
  quote: string
  requirement_text: string
  validation_status: 'accepted' | 'rejected'
  validation_errors: string[]
  needs_review: boolean
  review_reason: string | null
  model: string | null
  prompt_version: string | null
  context: string | null
}

export interface RequirementDetail {
  requirement: Requirement
  audits: { action: string; detail: string; created_at: string }[]
  blocks: SourceBlock[]
  suggestion: Suggestion | null
}

export interface UploadResult {
  id: string
  name: string
  requirement_count: number
  page_count: number
  block_count: number
  run: { run_id: string; mode: ExtractMode; status: string; error?: string; requirements_created: number; stats: RunStats }
  parser: { parser_version: string; pages: number; ocr_pages: number[]; blocks: number; warnings: string[] }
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
  parser_version: string
  block_count: number
  ocr_page_count: number
  last_run_id: string | null
}

export interface DocumentDetail extends Omit<DocumentSummary, 'sha256'> {
  pages: { page: number; text: string }[]
  requirements: Requirement[]
  runs: ExtractionRun[]
}

export interface DashboardData {
  stats: { total: number; mandatory: number; approved: number; unknown: number; high_risk: number; needs_review: number; llm_sourced: number }
  documents: number
  disciplines: { name: string; value: number }[]
  statuses: { name: string; value: number }[]
  audits: { id: number; requirement_id: string | null; action: string; detail: string; created_at: string }[]
  embedding: EmbeddingInfo
  llm: LLMInfo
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
  state: 'active' | 'planned' | 'unconfigured'
  implementation: string
  boundary: string
}
