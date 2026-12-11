import { useEffect, useSyncExternalStore } from 'react'
import type { ExtractMode, JobStatus } from '../types'
import { isTerminal, jobFinishedNotice } from './jobStatus'

/**
 * 界面见过的每一个任务的当前样子，按任务 id 存放。
 *
 * 文档列表的每一行只带一个任务（当前任务：有进行中的任务时是其中最近创建的那个，否则是最近结束的那个），文档详情只带最近 5 个。
 * 同一份文档上同时有几个任务在进行时（例如较早的模型任务还在调用，之后又建了一个规则任务），列表行里只有其中一个；
 * 所以凡是界面拿到过的任务都在这里记一份，列表行据此继续显示、取消和轮询其余那些，它们结束时也能提示一次、刷新一次。
 */
export interface KnownJob {
  id: string
  documentId: string
  documentName: string
  mode: ExtractMode
  status: JobStatus
  cancel_requested: boolean
  units_done: number
  units_total: number
}

/** 可以记下来的任务：完整的任务对象，或者列表行里带的摘要。 */
export type JobLike = Pick<KnownJob, 'id' | 'mode' | 'status' | 'cancel_requested' | 'units_done' | 'units_total'> & { document_id?: string | null }

let snapshot: ReadonlyMap<string, KnownJob> = new Map()
const listeners = new Set<() => void>()
const noticeListeners = new Set<(message: string) => void>()
/** 记录的标准形状（订阅、读快照）：useKnownJobs 用它，测试也可以直接用。 */
export const knownJobsStore = {
  subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener) } },
  getSnapshot: () => snapshot,
}

/** 订阅"某个任务刚刚结束"的提示。整个页面注册一次（useJobNotices），记下任务的地方不用各自转交，也就不会漏掉。 */
export const subscribeJobNotices = (listener: (message: string) => void) => { noticeListeners.add(listener); return () => { noticeListeners.delete(listener) } }

const isSame = (a: KnownJob, b: KnownJob) => a.documentId === b.documentId && a.documentName === b.documentName && a.mode === b.mode
  && a.status === b.status && a.cancel_requested === b.cancel_requested && a.units_done === b.units_done && a.units_total === b.units_total

/**
 * 记下界面刚刚看到的一个任务（上传或新建任务的响应、文档详情、列表行的当前任务、轮询结果），只能在事件处理和 effect 里调用，渲染里不行。
 * 它从进行中走到终态时给出一条提示，而且只给一次；第一次见到、状态没变、见到时已经结束，都不提示。
 * 任务属于哪份文档：调用方知道就传 document；不知道（例如轮询拿到的任务对象）就用任务自带的 document_id，再没有就用上一次记下的。
 */
export function rememberJob(job: JobLike, document?: { id: string; name: string }): void {
  const before = snapshot.get(job.id)
  const known: KnownJob = {
    id: job.id,
    documentId: document?.id ?? job.document_id ?? before?.documentId ?? '',
    documentName: document?.name || before?.documentName || '',
    mode: job.mode,
    status: job.status,
    cancel_requested: job.cancel_requested,
    units_done: job.units_done,
    units_total: job.units_total,
  }
  if (before && isSame(before, known)) return
  const ended = before && !isTerminal(before.status) && isTerminal(job.status) && known.documentName
  snapshot = new Map(snapshot).set(job.id, known)
  for (const listener of listeners) listener()
  if (ended) for (const listener of noticeListeners) listener(jobFinishedNotice(job.status, known.documentName))
}

/** 任务从进行中走到终态时给出一条提示（每个任务只给一次）。App 里注册一次，所有记下任务的地方都走这一条路。 */
export function useJobNotices(notify: (message: string) => void): void {
  useEffect(() => subscribeJobNotices(notify), [notify])
}

// 这个页面自己创建的任务：它之前的任务界面都已经见过，不用再为它读一遍文档详情。
const createdHere = new Set<string>()

/** 新建任务（上传、开始分析）拿到响应时调用：记下它的初始状态，之后走到终态才会被当成一次变化来提示。 */
export function rememberCreatedJob(job: JobLike, document: { id: string; name: string }): void {
  createdHere.add(job.id)
  rememberJob(job, document)
}

/** 某份文档上除了列表行里那一个（shownId）之外、还在进行的任务。列表每行只带一个任务，其余进行中的要另外显示出来。 */
export function otherActiveJobs(jobs: ReadonlyMap<string, KnownJob>, documentId: string, shownId: string | null | undefined): KnownJob[] {
  return [...jobs.values()].filter(job => job.documentId === documentId && job.id !== shownId && !isTerminal(job.status))
}

// 已经为哪个"当前任务"读过文档详情。同一份文档上其余还在进行的任务只有详情里有，而列表接口每行只带一个任务。
const scanned = new Set<string>()

/** 列表里某一行换上一个新的当前任务时要不要读一次这份文档的详情：本页面自己创建的不用读，每个任务只读一次。 */
export function claimDetailScan(latestJobId: string): boolean {
  if (createdHere.has(latestJobId) || scanned.has(latestJobId)) return false
  scanned.add(latestJobId)
  return true
}

/** 读详情失败了：把这一次让出来，下一次刷新再读。 */
export function releaseDetailScan(latestJobId: string): void {
  scanned.delete(latestJobId)
}

/** 界面见过的全部任务（只读）。任何一处记下新状态，用到它的组件都会重新渲染。 */
export function useKnownJobs(): ReadonlyMap<string, KnownJob> {
  return useSyncExternalStore(knownJobsStore.subscribe, knownJobsStore.getSnapshot, knownJobsStore.getSnapshot)
}

/** 清空记录。页面重新加载时模块本来就是新的；这个函数给测试用。 */
export function resetKnownJobs(): void {
  snapshot = new Map()
  createdHere.clear()
  scanned.clear()
}
