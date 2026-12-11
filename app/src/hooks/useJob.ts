import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../lib/api'
import { isTerminal } from '../lib/jobStatus'
import type { AnalysisJob } from '../types'

export const POLL_INTERVAL_MS = 1500

interface PollHandler {
  onUpdate: (job: AnalysisJob) => void
  /** 请求失败：记下错误后继续轮询，直到 stop()。 */
  onError: (message: string) => void
  onFinished: (job: AnalysisJob) => void
}

/**
 * 轮询一个任务，直到它到终态或 stop() 被调用。
 * 上一次请求返回之后才安排下一次，请求不会叠加；到终态时调用一次 onFinished 并自己停下；
 * 请求失败不算终态（后端重启、网络抖动都会让一次请求失败），记下错误后照常轮询。
 * stop() 同时丢弃在途请求的结果：切换任务或卸载组件之后不会有迟到的更新。
 */
export function pollJob(fetchJob: () => Promise<AnalysisJob>, handler: PollHandler, intervalMs = POLL_INTERVAL_MS): () => void {
  let stopped = false
  let timer: ReturnType<typeof setTimeout> | undefined
  const tick = async () => {
    let next: AnalysisJob
    try {
      next = await fetchJob()
    } catch (reason) {
      if (stopped) return
      handler.onError(reason instanceof Error ? reason.message : '读取分析任务失败')
      timer = setTimeout(() => { void tick() }, intervalMs)
      return
    }
    if (stopped) return
    handler.onUpdate(next)
    if (isTerminal(next.status)) { handler.onFinished(next); return }
    timer = setTimeout(() => { void tick() }, intervalMs)
  }
  void tick()
  return () => { stopped = true; clearTimeout(timer) }
}

export interface JobHandlers {
  /** 每次拿到任务对象都会调用，包括到终态的那一次。 */
  onUpdate?: (job: AnalysisJob) => void
  /** 每个任务到终态时调用一次。 */
  onFinished?: (job: AnalysisJob) => void
}

/**
 * 跟踪文档详情里的一组任务（每 1.5 秒各读一次 GET /api/analysis/jobs/{id}），其中还在进行的会被轮询，到终态或卸载时停下。
 * 同一份文档上可能同时有几个任务在进行（例如较早的模型任务还在跑，之后又建了一个规则任务），所以不能只盯着最新那一个。
 * 返回的 jobs 与传入的一一对应：轮询拿到的最新对象优先于详情里那份（它只在重新读取详情时才更新）。
 * errorOf 是某个任务最近一次请求失败的原因，请求恢复之后清空。
 */
export function useJobs(stored: readonly AnalysisJob[], handlers: JobHandlers = {}) {
  const [snapshots, setSnapshots] = useState<Readonly<Record<string, AnalysisJob>>>({})
  const [failures, setFailures] = useState<Readonly<Record<string, string>>>({})
  // 回调放在 ref 里：调用方每次渲染传入新的函数也不会让轮询重新开始。
  const latest = useRef(handlers)
  useEffect(() => { latest.current = handlers }, [handlers])
  const jobs = stored.map(item => snapshots[item.id] ?? item)
  const activeKey = jobs.filter(item => !isTerminal(item.status)).map(item => item.id).join('\n')
  useEffect(() => {
    if (!activeKey) return
    const stops = activeKey.split('\n').map(id => pollJob(() => api.job(id), {
      onUpdate: job => {
        setSnapshots(current => ({ ...current, [id]: job }))
        setFailures(current => ({ ...current, [id]: '' }))
        latest.current.onUpdate?.(job)
      },
      onError: message => setFailures(current => ({ ...current, [id]: message })),
      onFinished: job => latest.current.onFinished?.(job),
    }))
    return () => { for (const stop of stops) stop() }
  }, [activeKey])
  // 取消接口会带回最新的任务对象，用它立刻反映"已请求取消"，不必等下一次轮询。
  const update = useCallback((job: AnalysisJob) => setSnapshots(current => ({ ...current, [job.id]: job })), [])
  return { jobs, errorOf: (id: string) => failures[id] || '', update }
}
