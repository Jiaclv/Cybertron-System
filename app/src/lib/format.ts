export const statusLabels: Record<string, string> = {
  unknown: '待判断', met: '符合', partial: '部分符合', gap: '存在偏差',
  pending: '待评审', in_review: '评审中', approved: '已批准', rejected: '已驳回',
}

export function shortId(id: string) {
  return id.split('-')[0].toUpperCase()
}

export function formatBytes(size: number) {
  return size < 1024 ? `${size} B` : `${(size / 1024).toFixed(1)} KB`
}

export function formatTime(value: string) {
  return new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }).format(new Date(value))
}

export function formatAuditDetail(action: string, detail: string) {
  if (action === 'extraction_run') {
    try {
      const run = JSON.parse(detail) as Record<string, number | string | null>
      return `模式 ${run.mode}${run.model ? ` · ${run.model}` : ''} · 新增 ${run.created} 条 · LLM 通过 ${run.llm_accepted} · 拒收 ${run.llm_rejected} · 需复核 ${run.needs_review}`
    } catch { return detail }
  }
  if (action !== 'requirement_updated') return detail
  try {
    const changes = JSON.parse(detail) as Record<string, string>
    const labels: Record<string, string> = { compliance_status: '符合性', workflow_state: '工作流', owner: '负责人', review_note: '评审意见' }
    const parts = Object.entries(changes).filter(([key]) => key !== 'cleared_review').map(([key, value]) => `${labels[key] || key}：${statusLabels[value] || value}`)
    if ('cleared_review' in changes) parts.push('已复核，清除标记')
    return parts.join(' · ')
  } catch { return detail }
}
