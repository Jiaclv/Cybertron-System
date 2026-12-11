import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../lib/api'
import type { RequirementDetail } from '../types'

/** 一次读取需求详情的结果：成功时带着详情；失败时 detail 是 null、error 是原因文字。 */
export interface DetailLoad {
  detail: RequirementDetail | null
  error: string
}

/**
 * 读一条需求的详情，失败不抛出：带回 null 和原因文字（接口给的说明，没有就写"读取需求详情失败"）。
 * 调用方据此显示原因和重试，而不是把失败当成"还没有读到"，一直停在"正在读取"。
 */
export async function loadRequirementDetail(read: () => Promise<RequirementDetail>): Promise<DetailLoad> {
  try {
    return { detail: await read(), error: '' }
  } catch (reason) {
    return { detail: null, error: reason instanceof Error && reason.message ? reason.message : '读取需求详情失败' }
  }
}

/**
 * 抽屉里的需求详情：挂载时读一次，读失败时给出原因，retry 重新读。
 * 抽屉关掉（或换了一条需求）之后回来的结果不生效。
 */
export function useRequirementDetail(id: string) {
  const [state, setState] = useState<DetailLoad>({ detail: null, error: '' })
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    void loadRequirementDetail(() => api.requirementDetail(id)).then(result => { if (alive.current) setState(result) })
    return () => { alive.current = false }
  }, [id])
  // 重试期间先回到"正在读取"，读到之后再换成详情或者新的失败原因。
  const retry = useCallback(() => {
    setState({ detail: null, error: '' })
    void loadRequirementDetail(() => api.requirementDetail(id)).then(result => { if (alive.current) setState(result) })
  }, [id])
  return { detail: state.detail, loadError: state.error, retry }
}
