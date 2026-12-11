import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AnalysisJob, JobStatus } from '../../types'
import { POLL_INTERVAL_MS, pollJob } from '../useJob'

function job(status: JobStatus, id = 'job1'): AnalysisJob {
  return {
    id, job_type: 'extraction', document_id: 'd1', requirement_id: null, mode: 'hybrid', status, stage: null, attempt: 1, cancel_requested: false,
    error_code: null, error: null, units_done: 0, units_total: 0, llm_calls: 0, prompt_tokens: 0, completion_tokens: 0, elapsed_ms: 0,
    provider: null, model: null, prompt_version: null, reasoning_effort: null, input_hash: 'a'.repeat(64), retry_of_job_id: null, run_id: null,
    result: null, created_at: '2026-12-10T00:00:00Z', started_at: null, finished_at: null,
  }
}

/** 让已经了结的请求的回调跑完。 */
const settle = () => vi.advanceTimersByTimeAsync(0)

describe('pollJob', () => {
  beforeEach(() => { vi.useFakeTimers() })
  afterEach(() => { vi.useRealTimers() })

  it('polls every interval while the job is in progress, then stops at a final state and reports it once', async () => {
    const states: JobStatus[] = ['running', 'validating', 'needs_review']
    const fetchJob = vi.fn(async () => job(states.shift() ?? 'cancelled'))
    const handler = { onUpdate: vi.fn(), onError: vi.fn(), onFinished: vi.fn() }
    pollJob(fetchJob, handler)
    expect(fetchJob).toHaveBeenCalledTimes(1)
    await settle()
    expect(handler.onUpdate).toHaveBeenLastCalledWith(expect.objectContaining({ status: 'running' }))

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS - 1)
    expect(fetchJob).toHaveBeenCalledTimes(1) // 上一次返回之后要等满一个间隔才发下一次
    await vi.advanceTimersByTimeAsync(1)
    await settle()
    expect(fetchJob).toHaveBeenCalledTimes(2)
    expect(handler.onUpdate).toHaveBeenLastCalledWith(expect.objectContaining({ status: 'validating' }))
    expect(handler.onFinished).not.toHaveBeenCalled()

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    await settle()
    expect(fetchJob).toHaveBeenCalledTimes(3)
    expect(handler.onUpdate).toHaveBeenLastCalledWith(expect.objectContaining({ status: 'needs_review' }))
    expect(handler.onFinished).toHaveBeenCalledTimes(1)
    expect(handler.onFinished).toHaveBeenCalledWith(expect.objectContaining({ status: 'needs_review' }))
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 20)
    expect(fetchJob).toHaveBeenCalledTimes(3) // 终态之后不再请求
    expect(handler.onFinished).toHaveBeenCalledTimes(1)
  })

  it('treats a failed request as a hiccup, not as the end of the job: it reports the error and keeps polling', async () => {
    let attempt = 0
    const fetchJob = vi.fn(async () => { attempt += 1; if (attempt === 1) throw new Error('连接被拒绝'); return job('cancelled') })
    const handler = { onUpdate: vi.fn(), onError: vi.fn(), onFinished: vi.fn() }
    pollJob(fetchJob, handler)
    await settle()
    expect(handler.onError).toHaveBeenCalledWith('连接被拒绝')
    expect(handler.onFinished).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    await settle()
    expect(fetchJob).toHaveBeenCalledTimes(2)
    expect(handler.onFinished).toHaveBeenCalledWith(expect.objectContaining({ status: 'cancelled' }))
  })

  it('uses a fallback message when the rejection carries no Error object', async () => {
    const fetchJob = vi.fn(async () => { throw 'boom' })
    const handler = { onUpdate: vi.fn(), onError: vi.fn(), onFinished: vi.fn() }
    const stop = pollJob(fetchJob, handler)
    await settle()
    expect(handler.onError).toHaveBeenCalledWith('读取分析任务失败')
    stop()
  })

  it('does not schedule anything after stop() and discards the response of a request already in flight', async () => {
    let resolve: (value: AnalysisJob) => void = () => undefined
    const fetchJob = vi.fn(() => new Promise<AnalysisJob>(done => { resolve = done }))
    const handler = { onUpdate: vi.fn(), onError: vi.fn(), onFinished: vi.fn() }
    const stop = pollJob(fetchJob, handler)
    stop()
    resolve(job('needs_review'))
    await settle()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 10)
    expect(handler.onUpdate).not.toHaveBeenCalled()
    expect(handler.onFinished).not.toHaveBeenCalled()
    expect(fetchJob).toHaveBeenCalledTimes(1)
  })

  it('ignores a failure that arrives after stop() instead of reporting it', async () => {
    let reject: (reason: Error) => void = () => undefined
    const fetchJob = vi.fn(() => new Promise<AnalysisJob>((_, fail) => { reject = fail }))
    const handler = { onUpdate: vi.fn(), onError: vi.fn(), onFinished: vi.fn() }
    const stop = pollJob(fetchJob, handler)
    stop()
    reject(new Error('late'))
    await settle()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 10)
    expect(handler.onError).not.toHaveBeenCalled()
    expect(fetchJob).toHaveBeenCalledTimes(1)
  })
})
