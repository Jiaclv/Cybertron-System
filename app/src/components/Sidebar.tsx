import { Blocks, FileSearch, Files, LayoutDashboard, ListChecks, X } from 'lucide-react'
import type { ViewKey } from '../types'

const items: { key: ViewKey; label: string; icon: typeof LayoutDashboard; index: string }[] = [
  { key: 'overview', label: '工作台总览', icon: LayoutDashboard, index: '01' },
  { key: 'requirements', label: '需求评审', icon: ListChecks, index: '02' },
  { key: 'documents', label: '文档中心', icon: Files, index: '03' },
  { key: 'search', label: '混合检索', icon: FileSearch, index: '04' },
  { key: 'modules', label: '模块与接入', icon: Blocks, index: '05' },
]

export function Sidebar({ active, onChange, mobile = false, onClose }: { active: ViewKey; onChange: (view: ViewKey) => void; mobile?: boolean; onClose?: () => void }) {
  return <aside className={mobile ? 'sidebar mobile-sidebar' : 'sidebar'} aria-label="主导航">
    <div className="brand">
      <div className="brand-mark" aria-hidden="true"><span>C</span><i /></div>
      <div><strong>赛博坦</strong><span>CYBERTRON / RM</span></div>
      {mobile && <button className="icon-button sidebar-close" onClick={onClose} aria-label="关闭导航"><X size={20} /></button>}
    </div>
    <div className="project-context">
      <span className="project-label">当前项目 · 内置样例</span>
      <strong>变压器出口投标（演示）</strong>
      <span>需求智能与投标评审</span>
    </div>
    <nav className="nav-list">
      <span className="nav-caption">工作空间</span>
      {items.map(item => {
        const Icon = item.icon
        return <button key={item.key} className={`nav-item ${active === item.key ? 'active' : ''}`} onClick={() => { onChange(item.key); onClose?.() }} aria-label={item.label} aria-current={active === item.key ? 'page' : undefined}>
          <Icon size={18} /><span>{item.label}</span><small>{item.index}</small>
        </button>
      })}
    </nav>
    <div className="sidebar-footer">
      <div className="runtime-row"><span className="live-dot" /><div><strong>本地工作区</strong><span>数据保存在本机 SQLite</span></div></div>
      <div className="sidebar-version"><span>LLM-FIRST BUILD</span><span>v0.2.0</span></div>
    </div>
  </aside>
}
