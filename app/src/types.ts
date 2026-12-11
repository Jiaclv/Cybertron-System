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

/** GET /api/settings/llm 与总览里的 llm。未配置：configured 为 false 并带 note；配置写错：configured 为 false 并带 error（真正的原因）。
 *  default_mode 和 unit_chars 只有 GET /api/settings/llm 返回，总览里的 llm 没有。 */
export interface LLMInfo {
  configured: boolean
  provider: string | null
  model: string | null
  base_url?: string
  api_key_configured?: boolean
  json_mode?: string
  max_tokens?: number
  temperature?: number
  reasoning_effort?: string | null
  timeout?: number
  note?: string
  error?: string
  default_mode?: ExtractMode
  unit_chars?: number
}

/** 需求里可以量化的参数。value 始终是字符串；comparator 归一之后只有 <、<=、=、>=、>、±、range 七种，null 表示没有比较关系。 */
export interface CandidateParameter {
  name: string
  value: string
  unit: string | null
  comparator: string | null
  tolerance: string | null
}

/** 需求引用的标准编号，只有 code 一个字段。 */
export interface StandardRef {
  code: string
}

/** 人工修改候选时可以带的字段。出现这里没有的字段后端直接拒绝（422），所以请求体只能从这里取。 */
export interface CandidatePatch {
  normalized_text?: string
  category?: string
  discipline?: string
  mandatory?: boolean
  modality?: string | null
  risk?: string
  risk_type?: string
  risk_reason?: string | null
  parameters?: CandidateParameter[]
  standards?: StandardRef[]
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
  /** 历史值；模型自报的置信度不再产出，任何界面都不把它显示成概率或百分比。 */
  confidence: number | null
  model: string | null
  prompt_version: string | null
  parameters: CandidateParameter[]
  standards: StandardRef[]
  /** 模型对这条需求标注的不确定原因；没有就是 null。 */
  uncertainty_reason: string | null
  /** 人工改过候选字段之后一直是 true；重跑不覆盖人工改过的候选。 */
  human_edited: boolean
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

/** 分析任务的状态：前三个进行中（会继续变化），后四个是终态。 */
export type JobStatus = 'queued' | 'running' | 'validating' | 'needs_review' | 'failed' | 'cancelled' | 'interrupted'
/** 任务失败时服务端给出的机器可读错误码；界面显示的是任务对象里的 error。 */
export type JobErrorCode =
  | 'llm_not_configured' | 'llm_configuration_invalid' | 'no_blocks'
  | 'call_budget_exceeded' | 'input_budget_exceeded' | 'time_budget_exceeded'
  | 'llm_call_failed' | 'embedding_unavailable' | 'internal_error' | 'service_restarted'

/** 抽取任务成功后的摘要；统计明细仍然从抽取运行（GET /api/runs/{run_id}）读。 */
export interface JobResult {
  run_id: string
  requirements_created: number
  duplicates_existing: number
  needs_review: number
}

/** 符合性任务成功后的摘要：生成了哪一条建议、模型给的状态、门 C 的结论。 */
export interface ComplianceJobResult {
  suggestion_id: string
  status: ComplianceStatus
  validation_status: ComplianceValidation
}

/** 检索重排任务成功后的摘要：每条结果的重排名次和模型给的适用性说明。 */
export interface RerankJobResult {
  items: { requirement_id: string; rerank_rank: number; applicable: boolean; reason: string | null }[]
  rerank_status: RerankStatus
  rerank_error: string | null
}

/** 任务的三种类型：抽取（按文档）、符合性建议（按需求）、检索重排（检索页发起）。 */
export type JobType = 'extraction' | 'compliance' | 'rerank'
/** 任务所处的阶段，只用于显示：抽取是 extracting；符合性依次是 retrieving、reranking（勾了重排才有）、suggesting；重排任务是 reranking。 */
export type JobStage = 'extracting' | 'retrieving' | 'reranking' | 'suggesting' | 'validating'

export interface AnalysisJob {
  id: string
  job_type: JobType
  /** 抽取任务所属的文档；符合性任务挂在需求上（这里是 null），重排任务两者都没有。 */
  document_id: string | null
  requirement_id: string | null
  mode: ExtractMode
  status: JobStatus
  stage: JobStage | null
  attempt: number
  cancel_requested: boolean
  error_code: JobErrorCode | null
  error: string | null
  units_done: number
  units_total: number
  llm_calls: number
  prompt_tokens: number
  completion_tokens: number
  /** 服务端计算：排队中为 0，进行中为已用时间，结束后为起止时间差。 */
  elapsed_ms: number
  provider: string | null
  model: string | null
  prompt_version: string | null
  reasoning_effort: string | null
  input_hash: string
  retry_of_job_id: string | null
  run_id: string | null
  /**
   * 抽取任务成功后的摘要。符合性任务和重排任务成功时的结果形状不同（ComplianceJobResult、RerankJobResult）：
   * 接口是同一个，这里不按任务类型区分联合类型，读那两类任务的结果要用 lib/compliance.ts 的 complianceResultOf / rerankResultOf，
   * 它们在运行时校验形状，不能直接按抽取结果的字段去取。
   */
  result: JobResult | null
  created_at: string
  started_at: string | null
  finished_at: string | null
}

/** 文档列表每行的最新任务摘要：任何状态的任务都在，所以终态（失败、取消、中断）也能显示在行内。 */
export interface JobSummary {
  id: string
  job_type: 'extraction'
  mode: ExtractMode
  status: JobStatus
  cancel_requested: boolean
  units_done: number
  units_total: number
  error_code: JobErrorCode | null
  created_at: string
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
  /** 由哪个分析任务提交；旧运行的这一列是空的。 */
  job_id: string | null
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
  parameters: CandidateParameter[]
  standards: StandardRef[]
  uncertainty_reason: string | null
  /** 建议行的决定始终与关联需求的工作流状态一致：pending ↔ pending，in_review / approved ↔ accepted，rejected ↔ rejected。 */
  decision: 'pending' | 'accepted' | 'rejected'
  /** 当前生效决定的时间；需求改回待评审或建议行继承关联需求的决定时是 null。 */
  decided_at: string | null
}

/** 证据条目的七种类型。后五种对日期敏感（价格、交期、法规、性能、产品版本），没有适用范围和生效日期就不能作为依据。 */
export type EvidenceKind = 'product_data' | 'standard_clause' | 'price' | 'delivery' | 'regulation' | 'performance' | 'product_version'
/** 证据的类型：七种证据条目，或者是已批准的历史需求（不复制，直接引用需求行）。 */
export type EvidenceLinkKind = EvidenceKind | 'historical_requirement'

/** GET /api/evidence 的证据条目。创建后不能修改，只能撤销（revoked_at 非空）。 */
export interface EvidenceItem {
  id: string
  kind: EvidenceKind
  title: string
  content: string
  source_ref: string
  /** 适用范围：型号、项目、地区等的键值对；没有就是空对象。 */
  scope: Record<string, string>
  valid_from: string | null
  valid_until: string | null
  version: string
  revoked_at: string | null
  revoke_reason: string | null
  created_at: string
}

/** POST /api/evidence 的请求体。后端拒绝没有在这里列出的字段（422）。 */
export interface EvidenceCreateBody {
  kind: EvidenceKind
  title: string
  content: string
  source_ref: string
  scope?: Record<string, string>
  valid_from?: string | null
  valid_until?: string | null
  version?: string
}

/** 检索快照里的一条候选。被引用的和没被引用的都带着来源、适用范围、日期和名次：快照落库之后这些字段补不回来。正文不在这里，只在 EvidenceLink 里。 */
export interface RetrievalCandidate {
  /** evidence:<id> 或 requirement:<id> */
  ref: string
  kind: EvidenceLinkKind
  title: string
  source_ref: string
  scope: Record<string, string>
  /** 证据条目：生效日期，YYYY-MM-DD；历史需求：批准时间（带时区的 ISO 时间戳）。显示时用 lib/compliance.ts 的 dateText。 */
  valid_from: string | null
  valid_until: string | null
  /** 证据条目的版本；历史需求是"修订 N"。 */
  version: string
  applicable: boolean
  /** 不适用的原因，以"……，不能作为依据"结尾；适用时为 null。 */
  inapplicable_reason: string | null
  /** 关键词路的名次；这一路没有召回它时为 null。 */
  keyword_rank: number | null
  /** 向量路的名次；这一路没有召回它时为 null。 */
  vector_rank: number | null
  fused_rank: number
  /** LLM 重排之后的名次（1 起）；没有启用重排、重排被拒收或者模型漏掉它时为 null。 */
  rerank_rank: number | null
  /** 重排时模型给的适用性说明；没有为 null。 */
  reason: string | null
  /** 是否被生成建议的模型引用。 */
  cited: boolean
}

/** 被模型引用的一条证据：候选的全部字段，加上正文。 */
export interface EvidenceLink extends Omit<RetrievalCandidate, 'cited'> {
  /** 正文，最多 500 字。 */
  text: string
}

/** LLM 重排的结果状态：applied 已应用、rejected 被确定性校验拒收（保留融合排序）、skipped 没有启用。 */
export type RerankStatus = 'applied' | 'rejected' | 'skipped'
/** 门 C 的结论：accepted 通过；rejected 被拒收（界面先看它，被拒收的建议永远不能被接受）；unknown_no_evidence 没有适用证据，没有调用模型。 */
export type ComplianceValidation = 'accepted' | 'rejected' | 'unknown_no_evidence'
/** 建议的决定：pending 待处理、accepted 已接受、rejected 已驳回、superseded 已被后来的建议或人工改动取代。 */
export type SuggestionDecision = 'pending' | 'accepted' | 'rejected' | 'superseded'

/** 生成建议时检索证据的快照：查询、两路名次、融合名次、Embedding 的提供者和全部候选的适用性。 */
export interface RetrievalSnapshot {
  query: string
  requirement_revision: number
  retrieved_at: string
  limit: number
  embedding: { provider: string; model: string; dimension: number }
  /** 关键词路的名次：证据引用 → 名次。 */
  keyword_rank: Record<string, number>
  /** 向量路的名次：证据引用 → 名次。 */
  vector_rank: Record<string, number>
  /** 两路用 RRF 融合后的名次与分数。 */
  fused_rank: { ref: string; rank: number; score: number }[]
  rerank_status: RerankStatus
  rerank_error: string | null
  /** 当前 Embedding 提供者下一条向量都没有时向量路为空，这里写明原因；没有警告为 null。 */
  vector_warning: string | null
  /** 检索到的全部候选，包括没被引用的。 */
  candidates: RetrievalCandidate[]
}

/** 一条符合性建议。它只是建议：只有人工接受才改变需求的正式符合性。 */
export interface ComplianceSuggestion {
  id: string
  requirement_id: string
  /** 生成它的任务；任务被删除后为 null。 */
  job_id: string | null
  /** 模型给的状态；没有调用模型（没有可用证据）时是 unknown。门 C 不改这个值：被拒收的建议照样保留模型的原样状态。 */
  status: ComplianceStatus
  validation_status: ComplianceValidation
  /** 形如"原因码: 详情"；原因码有 evidence_ref_unknown、evidence_not_applicable、status_without_evidence。 */
  validation_errors: string[]
  /** 被模型引用的证据；unknown_no_evidence 时为空。 */
  evidence_links: EvidenceLink[]
  assumptions: string[]
  deviation: string
  clarifications: string[]
  reason_summary: string
  retrieval_snapshot: RetrievalSnapshot
  rerank_status: RerankStatus
  rerank_error: string | null
  model: string | null
  /** compliance-v1；没有调用模型时为 null。 */
  prompt_version: string | null
  reasoning_effort: string | null
  decision: SuggestionDecision
  /** 接受时是备注，驳回时是原因，否则是空串。 */
  decision_note: string
  decided_at: string | null
  /** 所依赖的证据被撤销、取消批准或删除之后非空；这时它不能再被接受。 */
  invalidated_at: string | null
  invalid_reason: string | null
  /**
   * 被引用的证据里，按读取这一刻算已经不能作为依据的：证据过了失效日期、被删除，或者需求的类别被改成了日期敏感的类别。
   * 不落库，每次读取重新算，所以不会让建议失效；确认为别的结论之前要由界面拦住（后端是 409）。
   */
  unusable_evidence: { ref: string; reason: string }[]
  created_at: string
}

/** POST …/suggestions/{id}/accept 的请求体，全部可选：带了就覆盖建议上的对应字段。后端拒绝没有在这里列出的字段（422）。 */
export interface SuggestionAcceptBody {
  note?: string
  status?: ComplianceStatus
  deviation?: string
  clarifications?: string[]
  assumptions?: string[]
}

export interface RequirementDetail {
  requirement: Requirement
  audits: { action: string; detail: string; created_at: string }[]
  blocks: SourceBlock[]
  suggestion: Suggestion | null
  /** 这条需求的符合性建议，最新在前（包括被门 C 拒收的）。 */
  compliance_suggestions: ComplianceSuggestion[]
  /** 这条需求最近一个符合性任务；没有则 null。进行中的任务由抽屉里的建议面板接着轮询。 */
  compliance_job: AnalysisJob | null
}

/** 上传只做解析和入库：抽取由返回的任务（status 为 queued）异步完成，请求内不调用模型。 */
export interface UploadResult {
  id: string
  name: string
  page_count: number
  block_count: number
  /** parser 是 DocumentModel.summary()：block_kinds 是各种块的个数，chars 是解析出的字符数。 */
  parser: { parser_version: string; pages: number; ocr_pages: number[]; blocks: number; block_kinds: Record<string, number>; chars: number; warnings: string[] }
  job: AnalysisJob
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
  /** 文档的当前任务：有进行中的任务时是其中最近创建的那个，否则是最近结束的那个；这份文档还没有任务时为 null。 */
  last_job: JobSummary | null
}

/** 文档详情不带 last_job（它只加在文档列表的每一行上）：详情里的 jobs[0] 与列表行的 last_job 是同一个任务。 */
export interface DocumentDetail extends Omit<DocumentSummary, 'sha256' | 'last_job'> {
  pages: { page: number; text: string }[]
  requirements: Requirement[]
  runs: ExtractionRun[]
  /** 最近 5 个分析任务：进行中的在前（其中最近创建的在前），其次是最近结束的。同一份文档上可能同时有几个在进行。 */
  jobs: AnalysisJob[]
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

/** LLM 重排已应用时的一条检索结果：在原来的结果上多出重排名次和模型给的适用性说明。模型漏掉的候选排在后面，没有这三个字段。 */
export interface RerankedHit extends SearchHit {
  rerank_rank?: number
  rerank_applicable?: boolean
  rerank_reason?: string | null
}

export interface SearchResponse {
  items: SearchHit[]
  query: string
  mode: 'hybrid' | 'lexical' | 'semantic'
  warning: string | null
  embedding: EmbeddingInfo
}

/** POST /api/search 带 rerank 时先返回 202 和未重排的结果，重排由 job_id 指向的任务在后台做。 */
export interface SearchWithRerankResponse extends SearchResponse {
  job_id: string
}

export interface ModuleInfo {
  key: string
  name: string
  state: 'active' | 'planned' | 'unconfigured'
  implementation: string
  boundary: string
}

/** GET /api/taxonomy：标签集的名称到说明，界面用 Object.keys 取下拉选项。 */
export interface Taxonomy {
  version: string
  status: string
  categories: Record<string, string>
  disciplines: Record<string, string>
  risk_levels: Record<string, string>
  risk_types: Record<string, string>
}

export type AnalysisDiffKind = 'added' | 'removed' | 'modified' | 'reworded'

/** 一次抽取运行里通过校验的一条建议，重跑差异对比的对象。 */
export interface DiffCandidate {
  suggestion_id: string
  run_id: string
  source: RequirementSource
  block_ids: string[]
  quote: string
  requirement_text: string
  mandatory: boolean
  modality: string | null
  category: string | null
  discipline: string | null
  risk: string | null
  risk_type: string | null
  model: string | null
  parameters: CandidateParameter[]
  standards: StandardRef[]
}

export interface AnalysisDiffItem {
  kind: AnalysisDiffKind
  /** 基线运行里的那条；新增时为 null。 */
  base: DiffCandidate | null
  /** 目标运行里的那条；移除时为 null。 */
  target: DiffCandidate | null
  /** 修改的字段与两边的值；不是 modified 时是空对象。 */
  changes: Record<string, [unknown, unknown]>
  /** 这条建议当前关联的需求；关联的需求已被删除时为 null。 */
  requirement: { id: string; workflow_state: WorkflowState; revision: number; human_edited: boolean } | null
  /** 只在移除、且关联的需求已批准时为 true。 */
  approved_missing: boolean
}

export interface DiffSummary {
  added: number
  removed: number
  modified: number
  reworded: number
  unchanged: number
}

/** GET /api/documents/{id}/analysis-diff：两次抽取运行输出的只读对比，不改动任何需求。 */
export interface AnalysisDiff {
  document_id: string
  base_run_id: string
  target_run_id: string
  summary: DiffSummary
  items: AnalysisDiffItem[]
  note: string
}
