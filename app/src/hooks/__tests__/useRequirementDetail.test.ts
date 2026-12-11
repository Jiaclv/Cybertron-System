import { describe, expect, it, vi } from 'vitest'
import type { RequirementDetail } from '../../types'
import { loadRequirementDetail } from '../useRequirementDetail'

const detail = { requirement: { id: 'r1' }, audits: [], blocks: [], suggestion: null, compliance_suggestions: [], compliance_job: null } as unknown as RequirementDetail

// 详情读不到不能被当成"还没有读到"：以前失败时只是把详情设成 null，面板于是一直写着"正在读取"。
describe('loadRequirementDetail', () => {
  it('brings back the detail and no error when the read succeeds', async () => {
    expect(await loadRequirementDetail(async () => detail)).toEqual({ detail, error: '' })
  })

  it('brings back the reason the API gave instead of throwing when the read fails', async () => {
    expect(await loadRequirementDetail(async () => { throw new Error('请求失败（500）') })).toEqual({ detail: null, error: '请求失败（500）' })
    expect(await loadRequirementDetail(async () => { throw new Error('需求不存在') })).toEqual({ detail: null, error: '需求不存在' })
  })

  it('does not leave the reason blank when the rejection carries no message, and never returns a stale detail with an error', async () => {
    expect(await loadRequirementDetail(async () => { throw new Error('') })).toEqual({ detail: null, error: '读取需求详情失败' })
    expect(await loadRequirementDetail(async () => { throw 'boom' })).toEqual({ detail: null, error: '读取需求详情失败' })
    expect(await loadRequirementDetail(() => Promise.reject(new Error('x')))).toEqual({ detail: null, error: 'x' })
  })

  it('reads once per call', async () => {
    const read = vi.fn(async () => detail)
    await loadRequirementDetail(read)
    await loadRequirementDetail(read)
    expect(read).toHaveBeenCalledTimes(2)
  })
})
