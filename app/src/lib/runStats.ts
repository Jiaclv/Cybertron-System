import type { ExtractionRun } from '../types'

export function judgedBlocks(run: ExtractionRun): number {
  const verdicts = run.stats.verdicts ?? {}
  return (verdicts.requirement ?? 0) + (verdicts.not_requirement ?? 0) + (verdicts.uncertain ?? 0)
}

/** LLM 判定过的块占可判定块的比例；没有模型参与时这个数字没有意义，返回 null。 */
export function coveragePercent(run: ExtractionRun): number | null {
  if (!run.llm_configured) return null
  const eligible = run.stats.eligible_blocks ?? 0
  return eligible ? Math.round(judgedBlocks(run) / eligible * 100) : 0
}

export function formatCoverage(run: ExtractionRun): string {
  const value = coveragePercent(run)
  return value === null ? '—' : `${value}%`
}

export function flaggedCandidates(run: ExtractionRun): number {
  return (run.stats.needs_review ?? 0) + (run.stats.needs_review_flagged_existing ?? 0)
}

export function totalTokens(run: ExtractionRun): number {
  return (run.stats.prompt_tokens ?? 0) + (run.stats.completion_tokens ?? 0)
}
