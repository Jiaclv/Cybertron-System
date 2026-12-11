import { describe, expect, it } from 'vitest'
import { errorDetail } from '../api'

// 后端自己拒绝请求时带一段中文说明；请求体没通过请求模型的校验时（例如 PATCH 带了没声明的字段），FastAPI 的 422 里 detail 是数组。
describe('errorDetail', () => {
  it('returns the Chinese explanation of an application error as it is', () => {
    expect(errorDetail({ detail: '需求已批准，不能修改候选内容：请先把工作流状态改回评审中' }, 409)).toBe('需求已批准，不能修改候选内容：请先把工作流状态改回评审中')
    expect(errorDetail({ detail: '向量计算失败，修改没有保存：ValueError' }, 503)).toBe('向量计算失败，修改没有保存：ValueError')
  })

  it('lists where and why a request body failed validation instead of printing [object Object]', () => {
    const extraField = { detail: [{ type: 'extra_forbidden', loc: ['body', 'block_ids'], msg: 'Extra inputs are not permitted', input: [] }] }
    expect(errorDetail(extraField, 422)).toBe('请求内容不合法：block_ids：Extra inputs are not permitted')
    const nested = { detail: [{ type: 'literal_error', loc: ['body', 'parameters', 0, 'comparator'], msg: 'Input should be one of the allowed values' }] }
    expect(errorDetail(nested, 422)).toBe('请求内容不合法：parameters.0.comparator：Input should be one of the allowed values')
    expect(errorDetail({ detail: [{ loc: ['query', 'mode'], msg: 'bad mode' }, { loc: ['query', 'limit'], msg: 'too large' }] }, 422)).toBe('请求内容不合法：query.mode：bad mode；query.limit：too large')
  })

  it('falls back to the status code when there is no readable detail', () => {
    for (const body of [null, 'Internal Server Error', {}, { detail: [] }, [], 'ok']) {
      expect(errorDetail(body, 500)).toBe('请求失败（500）')
    }
    expect(errorDetail({ detail: '' }, 400)).toBe('请求失败（400）')
  })

  it('prints a detail that is neither a string nor a list as JSON instead of losing it', () => {
    expect(errorDetail({ detail: { code: 'x', reason: 'y' } }, 400)).toBe('{"code":"x","reason":"y"}')
    expect(errorDetail({ detail: ['a', 1] }, 400)).toBe('请求内容不合法：a；1')
  })
})
