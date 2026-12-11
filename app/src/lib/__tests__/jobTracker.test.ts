import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { JobStatus } from '../../types'
import { jobFinishedNotice } from '../jobStatus'
import { claimDetailScan, knownJobsStore, otherActiveJobs, rememberCreatedJob, rememberJob, releaseDetailScan, resetKnownJobs, subscribeJobNotices } from '../jobTracker'
import type { JobLike, KnownJob } from '../jobTracker'

const ACTIVE: JobStatus[] = ['queued', 'running', 'validating']
const TERMINAL: JobStatus[] = ['needs_review', 'failed', 'cancelled', 'interrupted']
const spec = { id: 'doc1', name: '规范书.txt' }

function job(status: JobStatus, overrides: Partial<JobLike> = {}): JobLike {
  return { id: 'job1', mode: 'hybrid', status, cancel_requested: false, units_done: 0, units_total: 3, ...overrides }
}

/** 登记之后记录里存着的那一份。 */
const stored = (id = 'job1') => knownJobsStore.getSnapshot().get(id) as KnownJob

// 每个用例都从空的记录开始，并收下这一段里给出的全部提示。
let notices: string[]
let stopNotices: () => void
beforeEach(() => {
  resetKnownJobs()
  notices = []
  stopNotices = subscribeJobNotices(message => notices.push(message))
})
afterEach(() => { stopNotices() })

describe('rememberJob', () => {
  it('keeps the latest state and document of every job it has seen', () => {
    rememberJob(job('queued'), spec)
    rememberJob(job('running', { units_done: 1 }), spec)
    rememberJob(job('queued', { id: 'job2', mode: 'rules', units_total: 0 }), { id: 'doc2', name: '附录.txt' })
    expect(stored()).toMatchObject({ id: 'job1', documentId: 'doc1', documentName: '规范书.txt', mode: 'hybrid', status: 'running', units_done: 1, units_total: 3 })
    expect(stored('job2')).toMatchObject({ documentId: 'doc2', documentName: '附录.txt', mode: 'rules', status: 'queued', units_total: 0 })
  })

  it('announces a job reaching a final state exactly once, and only after it was seen in progress', () => {
    rememberJob(job('queued'), spec)
    rememberJob(job('running', { units_done: 1 }), spec)
    expect(notices).toEqual([])
    rememberJob(job('needs_review', { units_done: 3 }), spec)
    rememberJob(job('needs_review', { units_done: 3 }), spec)
    expect(notices).toEqual(['「规范书.txt」分析完成，候选已进入待评审'])
  })

  it('announces it wherever the final state was seen: a cancel response counts the same as a polled one', () => {
    // 行内取消一个排队中的任务：取消接口的响应里它已经是"已取消"，提示不能因为不是轮询看到的就丢掉。
    rememberJob(job('queued'), spec)
    rememberJob(job('cancelled', { cancel_requested: true, document_id: 'doc1' }))
    expect(notices).toEqual(['「规范书.txt」的分析任务已取消'])
  })

  it('uses the wording of the status a job ended with', () => {
    for (const status of TERMINAL) {
      resetKnownJobs()
      notices = []
      rememberJob(job('running'), spec)
      rememberJob(job(status), spec)
      expect(notices, status).toEqual([jobFinishedNotice(status, '规范书.txt')])
    }
  })

  it('does not announce jobs that were already final the first time they were seen', () => {
    // 页面打开时列表里都是历史任务：不能把它们当成"刚刚结束"来提示。
    for (const status of TERMINAL) rememberJob(job(status), spec)
    for (const status of ACTIVE) rememberJob(job(status), { id: 'doc2', name: '附录.txt' })
    expect(notices).toEqual([])
  })

  it('does not announce anything while a job stays in progress, cancellation request included', () => {
    rememberJob(job('running'), spec)
    rememberJob(job('running', { cancel_requested: true, units_done: 2 }), spec)
    rememberJob(job('validating', { cancel_requested: true, units_done: 3 }), spec)
    expect(notices).toEqual([])
    rememberJob(job('cancelled', { cancel_requested: true, units_done: 3 }), spec)
    expect(notices).toEqual(['「规范书.txt」的分析任务已取消'])
  })

  it('keeps the document of a job that is later seen without one, such as a polled job object', () => {
    // 列表行带着文档；之后轮询拿到的任务对象只有 document_id。
    rememberJob(job('running', { units_done: 1 }), spec)
    rememberJob(job('needs_review', { units_done: 3, document_id: 'doc1' }))
    expect(notices).toEqual(['「规范书.txt」分析完成，候选已进入待评审'])
    expect(stored()).toMatchObject({ documentId: 'doc1', documentName: '规范书.txt' })
  })

  it('takes the document id from the job object when the caller gives none, and stays silent if it never learns the name', () => {
    rememberJob(job('running', { document_id: 'doc9' }))
    rememberJob(job('needs_review', { document_id: 'doc9' }))
    expect(stored()).toMatchObject({ documentId: 'doc9', documentName: '' })
    expect(notices).toEqual([])
  })

  it('notifies the subscribers of the record only when something actually changed', () => {
    const listener = vi.fn()
    const unsubscribe = knownJobsStore.subscribe(listener)
    rememberJob(job('running', { units_done: 1 }), spec)
    expect(listener).toHaveBeenCalledTimes(1)
    const before = knownJobsStore.getSnapshot()
    rememberJob(job('running', { units_done: 1 }), spec)
    expect(knownJobsStore.getSnapshot()).toBe(before)
    expect(listener).toHaveBeenCalledTimes(1)
    rememberJob(job('running', { units_done: 2 }), spec)
    expect(listener).toHaveBeenCalledTimes(2)
    expect(knownJobsStore.getSnapshot().get('job1')?.units_done).toBe(2)
    unsubscribe()
    rememberJob(job('running', { units_done: 3 }), spec)
    expect(listener).toHaveBeenCalledTimes(2)
    // 状态一直在进行中：记录变了，但没有提示。
    expect(notices).toEqual([])
  })

  it('stops announcing to a subscriber that went away', () => {
    rememberJob(job('running'), spec)
    stopNotices()
    rememberJob(job('needs_review'), spec)
    expect(notices).toEqual([])
  })
})

describe('otherActiveJobs', () => {
  it('lists the jobs of a document that are still in progress besides the one the row carries', () => {
    // 同一份文档上两个任务一起在进行（较早的模型任务还在调用，之后建的规则任务在排队），列表每行只带其中一个。
    rememberJob(job('running', { id: 'model', units_done: 2 }), spec)
    rememberJob(job('queued', { id: 'rules', mode: 'rules', units_total: 0 }), spec)
    expect(otherActiveJobs(knownJobsStore.getSnapshot(), 'doc1', 'rules').map(item => item.id)).toEqual(['model'])
    // 行里带的是哪一个都一样：另一个还在进行的照样列出来，行里带的那个自己不重复。
    expect(otherActiveJobs(knownJobsStore.getSnapshot(), 'doc1', 'model').map(item => item.id)).toEqual(['rules'])
    rememberJob(job('cancelled', { id: 'model' }), spec)
    // 已经结束的不再列出。
    expect(otherActiveJobs(knownJobsStore.getSnapshot(), 'doc1', 'rules')).toEqual([])
  })

  it('keeps a job whose cancellation was requested until it really ends', () => {
    rememberJob(job('running', { id: 'model', cancel_requested: true }), spec)
    expect(otherActiveJobs(knownJobsStore.getSnapshot(), 'doc1', 'rules').map(item => [item.id, item.cancel_requested])).toEqual([['model', true]])
  })

  it('does not mix documents and works when the row has no job of its own', () => {
    rememberJob(job('queued', { id: 'other' }), { id: 'doc2', name: '附录.txt' })
    rememberJob(job('queued', { id: 'mine' }), spec)
    expect(otherActiveJobs(knownJobsStore.getSnapshot(), 'doc1', undefined).map(item => item.id)).toEqual(['mine'])
    expect(otherActiveJobs(knownJobsStore.getSnapshot(), 'doc1', null).map(item => item.id)).toEqual(['mine'])
    expect(otherActiveJobs(knownJobsStore.getSnapshot(), 'doc3', undefined)).toEqual([])
  })
})

describe('detail scan bookkeeping', () => {
  it('reads the document detail once for each new job the row carries, and again after a failed read', () => {
    expect(claimDetailScan('latest-1')).toBe(true)
    expect(claimDetailScan('latest-1')).toBe(false)
    expect(claimDetailScan('latest-2')).toBe(true)
    releaseDetailScan('latest-1')
    expect(claimDetailScan('latest-1')).toBe(true)
  })

  it('never reads it for a job this page created itself: everything before it has already been seen', () => {
    rememberCreatedJob(job('queued', { id: 'created' }), spec)
    expect(claimDetailScan('created')).toBe(false)
    releaseDetailScan('created')
    expect(claimDetailScan('created')).toBe(false)
    expect(stored('created')).toMatchObject({ status: 'queued', documentId: 'doc1', documentName: '规范书.txt' })
    // 刚建的任务是第一次见到：不提示。
    expect(notices).toEqual([])
  })
})
