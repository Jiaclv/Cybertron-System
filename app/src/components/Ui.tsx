import type { ReactNode } from 'react'
import { CircleAlert, Inbox } from 'lucide-react'
import { statusLabels } from '../lib/format'

export function StatusBadge({ value }: { value: string }) {
  return <span className={`status-badge status-${value}`}>{statusLabels[value] || value}</span>
}

export function RiskBadge({ value }: { value: string }) {
  const label = value === 'high' ? '高风险' : value === 'medium' ? '需关注' : '一般'
  return <span className={`risk-badge risk-${value}`}><span />{label}</span>
}

export function PageTitle({ eyebrow, title, description, actions }: { eyebrow?: string; title: string; description: string; actions?: ReactNode }) {
  return <div className="page-title">
    <div><div className="section-kicker">{eyebrow || 'CYBERTRON / WORKSPACE'}</div><h1>{title}</h1><p>{description}</p></div>
    {actions && <div className="page-actions">{actions}</div>}
  </div>
}

export function EmptyState({ title, detail, action }: { title: string; detail: string; action?: ReactNode }) {
  return <div className="empty-state"><Inbox size={25} /><strong>{title}</strong><p>{detail}</p>{action}</div>
}

export function InlineError({ message }: { message: string }) {
  return <div className="inline-error" role="alert"><CircleAlert size={17} /><span>{message}</span></div>
}
