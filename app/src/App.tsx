import { useCallback, useEffect, useRef, useState } from 'react'
import { CheckCircle2, Download, LoaderCircle, Menu, Search, X } from 'lucide-react'
import { Dashboard } from './components/Dashboard'
import { DocumentDialog, Documents } from './components/Documents'
import { Modules } from './components/Modules'
import { RequirementDrawer } from './components/RequirementDrawer'
import { Requirements } from './components/Requirements'
import { SearchView } from './components/SearchView'
import { Sidebar } from './components/Sidebar'
import { InlineError } from './components/Ui'
import { api } from './lib/api'
import { useJobNotices } from './lib/jobTracker'
import { positionOf, reviewQueue, stepRequirement } from './lib/requirementsFilter'
import type { DashboardData, DocumentSummary, Requirement, ViewKey } from './types'

const titles: Record<ViewKey, string> = { overview: '工作台总览', requirements: '需求评审', documents: '文档中心', search: '混合检索', modules: '模块与接入' }

export default function App() {
  const [view, setView] = useState<ViewKey>('overview')
  const [dashboard, setDashboard] = useState<DashboardData | null>(null)
  const [documents, setDocuments] = useState<DocumentSummary[]>([])
  const [requirements, setRequirements] = useState<Requirement[]>([])
  const [selected, setSelected] = useState<Requirement | null>(null)
  const [previewDocument, setPreviewDocument] = useState<string | null>(null)
  const [focusBlock, setFocusBlock] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [mobileNav, setMobileNav] = useState(false)
  const [globalQuery, setGlobalQuery] = useState('')
  const [searchQuery, setSearchQuery] = useState('')
  const [searchVersion, setSearchVersion] = useState(0)
  const [toast, setToast] = useState('')
  const toastTimer = useRef<number | null>(null)

  const notify = useCallback((message: string) => {
    setToast(message)
    if (toastTimer.current) window.clearTimeout(toastTimer.current)
    toastTimer.current = window.setTimeout(() => setToast(''), 4000)
  }, [])
  // 某个分析任务从进行中走到终态时的提示统一从这里发出：不管它的结束是在文档行、文档详情还是轮询里被看到的，都只提示一次。
  useJobNotices(notify)

  const loadAll = useCallback(async () => {
    const [dashboardData, documentData, requirementData] = await Promise.all([api.dashboard(), api.documents(), api.requirements({})])
    setDashboard(dashboardData)
    setDocuments(documentData.items)
    setRequirements(requirementData.items)
    setError('')
  }, [])

  useEffect(() => {
    const hydrate = async () => {
      await Promise.resolve()
      try { await loadAll() } catch (reason) {
        setError(reason instanceof Error ? reason.message : '无法连接本地服务')
      } finally { setLoading(false) }
    }
    void hydrate()
    return () => { if (toastTimer.current) window.clearTimeout(toastTimer.current) }
  }, [loadAll])

  const navigate = (next: ViewKey) => { setView(next); setMobileNav(false); window.scrollTo({ top: 0, behavior: 'instant' }) }
  const startSearch = (query: string) => {
    if (!query.trim()) return
    setSearchQuery(query.trim()); setSearchVersion(value => value + 1); setSelected(null); navigate('search')
  }
  // message 是候选操作自己的提示（接受、人工修改、驳回）；评审保存不带它，仍是"已保存，修订版本 N"。
  const saved = async (updated: Requirement, message?: string) => {
    setSelected(updated)
    setRequirements(items => items.map(item => item.id === updated.id ? updated : item))
    notify(message ?? `REQ-${updated.id.split('-')[0].toUpperCase()} 已保存，修订版本 ${updated.revision}`)
    const dashboardData = await api.dashboard()
    setDashboard(dashboardData)
  }
  const retry = () => { setLoading(true); loadAll().catch(reason => setError(reason.message)).finally(() => setLoading(false)) }

  return <div className="app-shell">
    <Sidebar active={view} onChange={navigate} />
    {mobileNav && <div className="mobile-nav-overlay" onClick={event => { if (event.target === event.currentTarget) setMobileNav(false) }}><Sidebar active={view} onChange={navigate} mobile onClose={() => setMobileNav(false)} /></div>}
    <main className="main-area">
      <header className="topbar">
        <div className="topbar-left"><button className="icon-button mobile-menu" onClick={() => setMobileNav(true)} aria-label="打开导航"><Menu size={21} /></button><span className="topbar-project">变压器出口投标 · 演示工作区</span><span className="topbar-separator">/</span><strong>{titles[view]}</strong></div>
        <div className="topbar-actions"><form className="global-search" onSubmit={event => { event.preventDefault(); startSearch(globalQuery) }}><Search size={16} /><input value={globalQuery} onChange={event => setGlobalQuery(event.target.value)} placeholder="检索需求与证据" aria-label="全局需求检索" /><kbd>Enter</kbd></form><a className="icon-button" href="/api/export/requirements.csv" download aria-label="导出全部需求" title="导出全部需求"><Download size={18} /></a><span className="user-chip" title="本地单用户工作区">PS</span></div>
      </header>
      <div className="content-area">
        {loading && <div className="initial-loading"><div className="loading-brand"><span>C</span></div><LoaderCircle className="spin" size={22} /><strong>正在连接赛博坦本地工作区</strong><p>读取文档、需求与模块状态…</p></div>}
        {!loading && error && <div className="fatal-state"><InlineError message={`${error}。请确认本地 API 服务已启动。`} /><button className="button button-primary" onClick={retry}>重新连接</button></div>}
        {!loading && !error && dashboard && <>
          {view === 'overview' && <Dashboard data={dashboard} highRisk={reviewQueue(requirements)} onNavigate={navigate} onSelectRequirement={setSelected} />}
          {view === 'requirements' && <Requirements items={requirements} onSelect={setSelected} />}
          {view === 'documents' && <Documents documents={documents} llmConfigured={Boolean(dashboard.llm.configured)} llmError={dashboard.llm.error || ''} onPreview={setPreviewDocument} onChanged={loadAll} notify={notify} onNavigate={navigate} />}
          {view === 'search' && <SearchView key={searchVersion} initialQuery={searchQuery} onSelect={setSelected} llmConfigured={Boolean(dashboard.llm.configured)} llmError={dashboard.llm.error || ''} onNavigate={navigate} notify={notify} />}
          {view === 'modules' && <Modules embedding={dashboard.embedding} llm={dashboard.llm} notify={notify} onChanged={loadAll} />}
        </>}
      </div>
    </main>
    {/* 抽屉的 key 是需求 id 加修订版本：接受符合性建议、保存评审都会让修订版本变化，抽屉整体重新挂载，表单状态重新取自最新的需求。 */}
    {selected && <RequirementDrawer key={`${selected.id}-${selected.revision}`} item={selected} position={positionOf(requirements, selected.id)} onClose={() => setSelected(null)} onSaved={saved} onStep={offset => { const next = stepRequirement(requirements, selected.id, offset); if (next) setSelected(next) }} onLocate={item => { setSelected(null); navigate('documents'); setPreviewDocument(item.document_id); setFocusBlock(item.block_ids[0] ?? null) }} onFindSimilar={item => startSearch(item.original_text.slice(0, 100))} llmConfigured={Boolean(dashboard?.llm.configured)} llmError={dashboard?.llm.error || ''} onNavigate={navigate} notify={notify} />}
    {previewDocument && dashboard && <DocumentDialog id={previewDocument} focusBlockId={focusBlock} llmConfigured={Boolean(dashboard.llm.configured)} llmError={dashboard.llm.error || ''} onClose={() => { setPreviewDocument(null); setFocusBlock(null) }} onChanged={loadAll} notify={notify} onNavigate={navigate} />}
    {toast && <div className="toast" role="status"><CheckCircle2 size={18} /><span>{toast}</span><button className="icon-button" onClick={() => setToast('')} aria-label="关闭提示"><X size={16} /></button></div>}
  </div>
}
