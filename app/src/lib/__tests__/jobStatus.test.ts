import { describe, expect, it } from 'vitest'
import type { AnalysisJob, JobStatus } from '../../types'
import { canCancel, formatElapsed, formatProgress, isTerminal, jobErrorHint, jobFinishedNotice, jobStatusLabel, shouldPoll, visibleJobs } from '../jobStatus'

const ACTIVE: JobStatus[] = ['queued', 'running', 'validating']
const TERMINAL: JobStatus[] = ['needs_review', 'failed', 'cancelled', 'interrupted']

function job(status: JobStatus, overrides: Partial<AnalysisJob> = {}): AnalysisJob {
  return {
    id: 'job1', job_type: 'extraction', document_id: 'd1', requirement_id: null, mode: 'hybrid', status, stage: null, attempt: 1, cancel_requested: false,
    error_code: null, error: null, units_done: 0, units_total: 0, llm_calls: 0, prompt_tokens: 0, completion_tokens: 0, elapsed_ms: 0,
    provider: null, model: null, prompt_version: null, reasoning_effort: null, input_hash: 'a'.repeat(64), retry_of_job_id: null, run_id: null,
    result: null, created_at: '2026-12-10T00:00:00Z', started_at: null, finished_at: null,
    ...overrides,
  }
}

describe('job states', () => {
  it('treats queued, running and validating as in progress and the other four as final', () => {
    for (const status of ACTIVE) {
      expect(isTerminal(status)).toBe(false)
      expect(shouldPoll(job(status))).toBe(true)
    }
    for (const status of TERMINAL) {
      expect(isTerminal(status)).toBe(true)
      expect(shouldPoll(job(status))).toBe(false)
    }
  })

  it('keeps polling a job whose cancellation was requested until it reaches a final state', () => {
    expect(shouldPoll(job('running', { cancel_requested: true }))).toBe(true)
    expect(canCancel(job('running', { cancel_requested: true }))).toBe(false)
  })

  it('offers cancellation only for in-progress jobs that have not asked for it yet', () => {
    for (const status of ACTIVE) expect(canCancel(job(status))).toBe(true)
    for (const status of TERMINAL) expect(canCancel(job(status))).toBe(false)
    expect(canCancel(job('queued', { cancel_requested: true }))).toBe(false)
  })
})

describe('jobStatusLabel', () => {
  it('uses the agreed Chinese wording shared with the browser acceptance script', () => {
    const labels: Record<JobStatus, string> = {
      queued: '排队中', running: '进行中', validating: '校验并写入',
      needs_review: '分析完成，待评审', failed: '分析失败', cancelled: '已取消', interrupted: '已中断',
    }
    for (const [status, label] of Object.entries(labels) as [JobStatus, string][]) expect(jobStatusLabel(job(status))).toBe(label)
  })

  it('says the job is being cancelled while a requested cancellation is still pending', () => {
    for (const status of ACTIVE) expect(jobStatusLabel(job(status, { cancel_requested: true }))).toBe('正在取消')
    // 已经到终态之后，取消标记不再改变显示：排队中取消的任务就是"已取消"。
    expect(jobStatusLabel(job('cancelled', { cancel_requested: true }))).toBe('已取消')
    expect(jobStatusLabel(job('interrupted', { cancel_requested: true }))).toBe('已中断')
  })

  it('shows an unknown status as it is instead of inventing a label', () => {
    expect(jobStatusLabel(job('paused' as JobStatus))).toBe('paused')
  })

  it('never contains a percentage', () => {
    for (const status of [...ACTIVE, ...TERMINAL]) {
      expect(jobStatusLabel(job(status, { units_done: 3, units_total: 12 }))).not.toMatch(/[%％]/)
    }
  })
})

describe('formatProgress', () => {
  it('reports the real unit counts of model-backed jobs', () => {
    expect(formatProgress(job('running', { units_done: 3, units_total: 12 }))).toBe('已处理 3 / 12 单元')
    expect(formatProgress(job('queued', { units_done: 0, units_total: 5 }))).toBe('已处理 0 / 5 单元')
  })

  it('shows nothing for rule jobs, which have no units', () => {
    expect(formatProgress(job('needs_review', { mode: 'rules' }))).toBe('')
    expect(formatProgress(job('needs_review', { units_total: -1 }))).toBe('')
  })

  it('is a count, never a percentage or an estimate', () => {
    expect(formatProgress(job('running', { units_done: 1, units_total: 4 }))).not.toMatch(/[%％]/)
    expect(formatProgress(job('validating', { units_done: 4, units_total: 4 }))).toBe('已处理 4 / 4 单元')
  })
})

describe('formatElapsed', () => {
  it('converts the server-side elapsed time without inventing progress', () => {
    expect(formatElapsed(0)).toBe('0 秒')
    expect(formatElapsed(8)).toBe('8 毫秒')
    expect(formatElapsed(320)).toBe('320 毫秒')
    expect(formatElapsed(7240)).toBe('7.2 秒')
    expect(formatElapsed(184000)).toBe('184 秒')
    expect(formatElapsed(Number.NaN)).toBe('0 秒')
  })
})

describe('visibleJobs', () => {
  it('shows every job that is still in progress plus the most recently finished one, in the order the backend gives', () => {
    // 后端的顺序：进行中的在前（其中最近创建的在前），其次是最近结束的。同一份文档上可能同时有几个在进行，不能只看第一个。
    const jobs = [job('queued', { id: 'newer-queued' }), job('running', { id: 'older-running' }), job('needs_review', { id: 'last-finished' }), job('cancelled', { id: 'older-finished' })]
    expect(visibleJobs(jobs).map(item => item.id)).toEqual(['newer-queued', 'older-running', 'last-finished'])
  })

  it('shows the most recently finished job alone once nothing is in progress, even when an older one is still cancelling', () => {
    expect(visibleJobs([job('failed', { id: 'a' }), job('needs_review', { id: 'b' })]).map(item => item.id)).toEqual(['a'])
    // 已经请求取消、还没到终态的任务仍然算在进行中。
    expect(visibleJobs([job('running', { id: 'cancelling', cancel_requested: true }), job('failed', { id: 'failed' })]).map(item => item.id)).toEqual(['cancelling', 'failed'])
    expect(visibleJobs([])).toEqual([])
  })
})

describe('job error hints and finish notices', () => {
  it('adds a next step only for error codes whose backend message states the fact but not what to do', () => {
    // 配置写错的原因里带着变量名；预算和并发那几个变量只有任务读，"模块与接入"不显示，所以不让人去那里找。
    expect(jobErrorHint('llm_configuration_invalid')).toMatch(/配置写错不算"未配置"/)
    expect(jobErrorHint('llm_configuration_invalid')).toMatch(/改正 \.env 并重启/)
    expect(jobErrorHint('llm_configuration_invalid')).not.toMatch(/模块与接入/)
    for (const code of ['input_budget_exceeded', 'time_budget_exceeded']) {
      expect(jobErrorHint(code), code).toMatch(/调大.*上限后重试/)
      expect(jobErrorHint(code), code).toMatch(/改用规则通道/)
    }
    for (const code of ['llm_call_failed', 'embedding_unavailable', 'internal_error']) expect(jobErrorHint(code), code).toMatch(/重试/)
  })

  it('does not repeat what the backend message already says, and says nothing without an error code', () => {
    // 这几个错误码的原因本身已经写了做法（配置模型或改用规则通道、调大上限后重试、删除后重新上传、可以重试）。
    for (const code of ['llm_not_configured', 'no_blocks', 'call_budget_exceeded', 'service_restarted']) expect(jobErrorHint(code), code).toBe('')
    // 后端的原因里已经写了变量名和"未写入任何数据"，提示不再抄一遍。
    for (const code of ['llm_configuration_invalid', 'input_budget_exceeded', 'time_budget_exceeded', 'embedding_unavailable']) {
      expect(jobErrorHint(code), code).not.toMatch(/CYBERTRON_/)
      expect(jobErrorHint(code), code).not.toMatch(/未写入任何数据/)
    }
    expect(jobErrorHint(null)).toBe('')
    expect(jobErrorHint('something_new')).toBe('')
  })

  it('notifies once a job reaches a final state, with wording that matches its status', () => {
    expect(jobFinishedNotice('needs_review', '规范书.txt')).toBe('「规范书.txt」分析完成，候选已进入待评审')
    expect(jobFinishedNotice('failed', '规范书.txt')).toMatch(/^「规范书.txt」分析失败/)
    expect(jobFinishedNotice('cancelled', '规范书.txt')).toBe('「规范书.txt」的分析任务已取消')
    expect(jobFinishedNotice('interrupted', '规范书.txt')).toMatch(/^「规范书.txt」的分析任务已中断/)
    for (const status of ACTIVE) expect(jobFinishedNotice(status, '规范书.txt')).toBe('')
  })
})
