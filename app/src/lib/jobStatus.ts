import type { AnalysisJob, JobStatus } from '../types'

// 进行中的三个状态会继续变化；其余（needs_review、failed、cancelled、interrupted）都是终态。
const ACTIVE_STATUSES: readonly JobStatus[] = ['queued', 'running', 'validating']

// 界面与验收脚本共用的状态文字（docs/LLM_FIRST_DESIGN.md 11.4："待评审"是任务状态，不是需求上的"需复核"标记）。
const STATUS_LABELS: Record<JobStatus, string> = {
  queued: '排队中',
  running: '进行中',
  validating: '校验并写入',
  needs_review: '分析完成，待评审',
  failed: '分析失败',
  cancelled: '已取消',
  interrupted: '已中断',
}

// 各错误码对应的下一步。任务对象里的 error 是后端给的原因，里面已经写了是哪一项出了问题（变量名也在里面），界面原样显示；
// 只有原因里没说"接下来能不能重试、会不会退回规则通道"的错误码才在这里补一句，免得同一个意思在卡片上出现两遍。
// 没有提示的错误码，原因本身已经写了做法：未配置（选规则通道或配置模型后重启）、超过调用上限（调大上限后重试）、没有块、服务重启（可以重试）。
const ERROR_HINTS: Record<string, string> = {
  // 预算和并发这四个变量只有任务读，"模块与接入"不显示它们，所以不让人去那里找原因，照卡片上的原因改。
  llm_configuration_invalid: '配置写错不算"未配置"：按上面的原因改正 .env 并重启后再重试。',
  input_budget_exceeded: '可以调大上面的上限后重试，或者改用规则通道。',
  time_budget_exceeded: '可以调大上面的上限后重试，或者改用规则通道。',
  llm_call_failed: '模型服务恢复后可以直接重试。',
  embedding_unavailable: '向量服务恢复后可以直接重试。',
  internal_error: '可以直接重试；这次没有写入任何数据。',
}

type StatusLike = Pick<AnalysisJob, 'status' | 'cancel_requested'>

/** 终态之后任务不会再变化。不认识的状态也按终态处理：宁可停下轮询，也不对着一个不会变的任务一直请求。 */
export function isTerminal(status: JobStatus): boolean {
  return !ACTIVE_STATUSES.includes(status)
}

/** 进行中的任务才会变化，需要轮询；已请求取消、还没走到终态的任务同样要继续看。 */
export function shouldPoll(job: StatusLike): boolean {
  return !isTerminal(job.status)
}

/** 已结束的任务不能再取消（后端返回 409）；已经请求过取消的也不必再提一次。 */
export function canCancel(job: StatusLike): boolean {
  return !isTerminal(job.status) && !job.cancel_requested
}

export function jobStatusLabel(job: StatusLike): string {
  if (!isTerminal(job.status) && job.cancel_requested) return '正在取消'
  return STATUS_LABELS[job.status] ?? job.status
}

/** 真实的单元计数，只在按单元调用模型的任务上显示；规则任务没有单元，返回空串。任何地方都不换算成百分比。 */
export function formatProgress(job: Pick<AnalysisJob, 'units_done' | 'units_total'>): string {
  if (job.units_total <= 0) return ''
  return `已处理 ${job.units_done} / ${job.units_total} 单元`
}

/** 服务端算好的已用时，如实换算：不足 1 秒写成毫秒（规则任务常常几十毫秒，写成 0.0 秒反而看不出长短），其余写成秒。 */
export function formatElapsed(elapsedMs: number): string {
  if (!Number.isFinite(elapsedMs) || elapsedMs <= 0) return '0 秒'
  if (elapsedMs < 1000) return `${Math.round(elapsedMs)} 毫秒`
  return elapsedMs < 10000 ? `${(elapsedMs / 1000).toFixed(1)} 秒` : `${Math.round(elapsedMs / 1000)} 秒`
}

/** 某个错误码下界面要补充的下一步；原因里已经写了做法的错误码、没有错误码或不认识的码都返回空串。 */
export function jobErrorHint(code: string | null): string {
  return code ? ERROR_HINTS[code] || '' : ''
}

/**
 * 文档详情里要显示任务卡片的那几个任务，顺序沿用后端给的（进行中的在前，其次是最近结束的那个）：
 * 所有还在进行的都显示——它们会变，使用者要能看着进度、能取消，同一份文档上可能同时有好几个；
 * 再加上最近结束的那一个，结果、失败原因和"重试""改用规则通道"都在它上面。
 */
export function visibleJobs<T extends { status: JobStatus }>(jobs: readonly T[]): T[] {
  const latestEnded = jobs.findIndex(item => isTerminal(item.status))
  return jobs.filter((item, index) => !isTerminal(item.status) || index === latestEnded)
}

/** 任务从进行中走到终态时给使用者的提示；不是终态时返回空串。 */
export function jobFinishedNotice(status: JobStatus, name: string): string {
  switch (status) {
    case 'needs_review': return `「${name}」分析完成，候选已进入待评审`
    case 'failed': return `「${name}」分析失败，请打开文档解析详情查看原因`
    case 'cancelled': return `「${name}」的分析任务已取消`
    case 'interrupted': return `「${name}」的分析任务已中断（服务重启时仍在进行），可以重试`
    default: return ''
  }
}
