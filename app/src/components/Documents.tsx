import { useCallback, useEffect, useRef, useState } from 'react'
import { FileText, FileUp, LoaderCircle, RefreshCw, ScanLine, Trash2, UploadCloud, X } from 'lucide-react'
import { api } from '../lib/api'
import type { DocumentBlock, DocumentDetail, DocumentSummary, ExtractMode, ExtractionRun } from '../types'
import { formatBytes, formatTime } from '../lib/format'
import { flaggedCandidates, formatCoverage, totalTokens } from '../lib/runStats'
import { EmptyState, InlineError, PageTitle, StatusBadge } from './Ui'

const modeLabels: Record<ExtractMode, string> = { rules: '仅规则通道', llm: '仅 LLM', hybrid: 'LLM + 规则安全网' }
const verdictLabels: Record<string, string> = { requirement: '需求', not_requirement: '非需求', uncertain: '不确定', missing: '未判定', not_processed: '未处理（达到上限）', skipped: '跳过', needs_ocr: '需 OCR', rule_hit: '规则命中', no_rule_hit: '无命中', rule_hit_uncovered: '规则补入' }
const blockKindLabels: Record<string, string> = { heading: '标题', paragraph: '段落', list_item: '列表项', table: '表格', header_footer: '页眉页脚', image_only_page: '无文本层页' }

function RunPanel({ run }: { run: ExtractionRun }) {
  const stats = run.stats
  return <section className="run-panel">
    <div className="panel-heading"><div><span className="section-kicker">EXTRACTION RUN</span><h2>{modeLabels[run.mode]} {run.status === 'failed' && <StatusBadge value="rejected" />}</h2></div><span className="quiet-label">{run.model || '无模型参与'} · {formatTime(run.created_at)}</span></div>
    {run.status === 'failed' && <InlineError message={run.error || '抽取运行失败'} />}
    <div className="run-strip">
      <div><span>块判定覆盖率</span><strong>{formatCoverage(run)}</strong></div>
      <div><span>LLM 建议通过</span><strong>{stats.llm_accepted}</strong></div>
      <div><span>校验门拒收</span><strong>{stats.llm_rejected}</strong></div>
      <div><span>需复核候选</span><strong>{flaggedCandidates(run)}</strong></div>
      <div><span>{run.mode === 'llm' ? '规则命中未覆盖块' : '安全网补入'}</span><strong>{run.mode === 'llm' ? stats.rule_hits_uncovered_blocks.length : stats.rule_candidates_added}</strong></div>
      <div><span>Token</span><strong>{totalTokens(run)}</strong></div>
    </div>
    <details className="run-details"><summary>判定明细与警告</summary>
      <p>{Object.entries(stats.verdicts).map(([key, value]) => `${verdictLabels[key] || key} ${value}`).join(' · ')}</p>
      {Object.keys(stats.rejected_by_reason).length > 0 && <p>拒收原因：{Object.entries(stats.rejected_by_reason).map(([key, value]) => `${key} ${value}`).join(' · ')}</p>}
      {stats.warnings.map(warning => <p key={warning} className="warning-line">{warning}</p>)}
    </details>
  </section>
}

interface DialogProps {
  id: string
  focusBlockId: string | null
  onClose: () => void
  onChanged: () => Promise<void>
  notify: (message: string) => void
}

export function DocumentDialog({ id, focusBlockId, onClose, onChanged, notify }: DialogProps) {
  const ref = useRef<HTMLDialogElement>(null)
  const pageRef = useRef<HTMLDivElement>(null)
  const [document, setDocument] = useState<DocumentDetail | null>(null)
  const [blocks, setBlocks] = useState<DocumentBlock[]>([])
  const [page, setPage] = useState(1)
  const [focusId, setFocusId] = useState<string | null>(focusBlockId)
  const [showIds, setShowIds] = useState(false)
  const [flash, setFlash] = useState(false)
  const [error, setError] = useState('')
  const [mode, setMode] = useState<ExtractMode>('hybrid')
  const [rerunning, setRerunning] = useState(false)
  const load = useCallback(() => Promise.all([api.document(id), api.blocks(id)]).then(([detail, blockData]) => { setDocument(detail); setBlocks(blockData.items) }).catch(reason => setError(reason.message)), [id])
  useEffect(() => {
    const dialog = ref.current
    dialog?.showModal()
    load()
    return () => dialog?.close()
  }, [load])
  useEffect(() => { setFocusId(focusBlockId) }, [focusBlockId])
  // 没有分页信息的文档（DOCX）所有块都算第 1 页，与查看器的单页全文一致。
  const noPageInfo = blocks.length > 0 && blocks.every(item => item.page == null)
  const pageOf = useCallback((block: DocumentBlock) => block.page ?? (noPageInfo ? 1 : null), [noPageInfo])
  useEffect(() => {
    const block = focusId ? blocks.find(item => item.id === focusId) : null
    if (!block) return
    const target = pageOf(block)
    if (target == null) return
    if (target !== page) { setPage(target); return }
    const frame = requestAnimationFrame(() => {
      pageRef.current?.querySelector<HTMLElement>('[data-focused="true"]')?.scrollIntoView({ block: 'center', behavior: 'smooth' })
      setFlash(true)
    })
    const timer = window.setTimeout(() => setFlash(false), 1400)
    return () => { cancelAnimationFrame(frame); window.clearTimeout(timer) }
  }, [focusId, blocks, page, pageOf])
  const rerun = async () => {
    setRerunning(true); setError('')
    try {
      const result = await api.extract(id, mode)
      if (result.status === 'failed') throw new Error(result.error || '抽取运行失败')
      load()
      await onChanged()
      notify(`${modeLabels[result.mode]}：新增 ${result.requirements_created} 条候选${result.stats.warnings.length ? '（有警告，见判定明细）' : ''}`)
    } catch (reason) { setError(reason instanceof Error ? reason.message : '重新抽取失败') } finally { setRerunning(false) }
  }
  const focusCandidate = (blockIds: string[]) => { if (blockIds[0]) setFocusId(blockIds[0]) }
  const pageBlocks = blocks.filter(item => pageOf(item) === page)
  return <dialog ref={ref} className="document-dialog" aria-label="文档解析详情" onCancel={event => { event.preventDefault(); onClose() }} onClick={event => { if (event.target === ref.current) onClose() }}>
    <div className="document-dialog-card">
      <div className="dialog-header"><div><span className="section-kicker">SOURCE DOCUMENT</span><h2>{document?.name || '正在读取文档'}</h2></div><button className="icon-button" onClick={onClose} aria-label="关闭文档"><X size={20} /></button></div>
      {error && <InlineError message={error} />}
      {!document && !error && <div className="loading-block"><LoaderCircle className="spin" size={24} /> 正在读取原文与定位信息…</div>}
      {document && <>
        <div className="parser-meta"><span>解析器 <code>{document.parser_version}</code></span><span>{document.block_count} 个块</span>{document.ocr_page_count > 0 && <span className="warning-line"><ScanLine size={13} /> {document.ocr_page_count} 页无文本层，需要 OCR</span>}</div>
        {document.runs[0] && <RunPanel run={document.runs[0]} />}
        <div className="rerun-bar"><label className="select-field"><span className="sr-only">抽取模式</span><select value={mode} onChange={event => setMode(event.target.value as ExtractMode)}>{(Object.keys(modeLabels) as ExtractMode[]).map(key => <option key={key} value={key}>{modeLabels[key]}</option>)}</select></label><button className="button button-secondary" onClick={rerun} disabled={rerunning}>{rerunning ? <LoaderCircle className="spin" size={15} /> : <RefreshCw size={15} />} 重新抽取</button><small>只新增候选，不改动已有人工评审；LLM 未配置时退回规则通道。</small></div>
        <div className="document-reader">
          <div className="page-tabs" aria-label="文档页面">{document.pages.map(item => <button key={item.page} className={page === item.page ? 'active' : ''} onClick={() => setPage(item.page)}>第 {item.page} 页</button>)}</div>
          <div className="source-page" ref={pageRef}>
            <div className="source-page-meta"><span>解析文本 · 只读{blocks.length ? ` · 本页 ${pageBlocks.length} 个块` : ''}</span><span className="viewer-tools"><label className="checkbox-field"><input type="checkbox" checked={showIds} onChange={event => setShowIds(event.target.checked)} /> 显示块编号</label><span>{document.requirement_count} 条需求候选</span></span></div>
            {blocks.length === 0 ? <pre>{document.pages.find(item => item.page === page)?.text}</pre> : pageBlocks.length === 0 ? <p className="empty-page">本页没有文本块{document.ocr_page_count > 0 ? '（可能是扫描页，需要 OCR）' : ''}。</p> : <div className="source-blocks-view">{pageBlocks.map(block => {
              const focused = focusId === block.id
              return <div key={block.id} className={`source-block${focused ? ' focused' : ''}${focused && flash ? ' flash' : ''}`} data-focused={focused} data-block-id={block.id} role="button" tabIndex={0} onClick={() => setFocusId(block.id)} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); setFocusId(block.id) } }}>
                {showIds && <code>{block.id} · {blockKindLabels[block.kind] || block.kind}</code>}
                {block.text}
              </div> })}</div>}
          </div>
          <aside className="document-requirements"><h3>本页候选</h3>{document.requirements.filter(item => item.source_locator.startsWith(`第 ${page} 页`)).map(item => <div className={`mini-requirement${focusId && item.block_ids.includes(focusId) ? ' active' : ''}`} key={item.id}><button className="mini-requirement-button" onClick={() => focusCandidate(item.block_ids)}><span>{item.source_locator}{item.needs_review && <b> · 需复核</b>}</span><p>{item.normalized_text !== item.original_text ? item.normalized_text : item.original_text}</p></button><StatusBadge value={item.workflow_state} /></div>)}{blocks.length > 0 && <small className="viewer-hint">点击候选或文本块可在左侧定位来源。</small>}</aside>
        </div>
      </>}
    </div>
  </dialog>
}

interface Props {
  documents: DocumentSummary[]
  llmConfigured: boolean
  onPreview: (id: string) => void
  onChanged: () => Promise<void>
  notify: (message: string) => void
}

export function Documents({ documents, llmConfigured, onPreview, onChanged, notify }: Props) {
  const input = useRef<HTMLInputElement>(null)
  const [uploading, setUploading] = useState(false)
  const [dragging, setDragging] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [elapsed, setElapsed] = useState(0)
  useEffect(() => {
    if (!uploading) { setElapsed(0); return }
    const started = Date.now()
    const timer = window.setInterval(() => setElapsed(Math.round((Date.now() - started) / 1000)), 1000)
    return () => window.clearInterval(timer)
  }, [uploading])
  const upload = async (file?: File) => {
    if (!file) return
    setUploading(true); setError(''); setNotice('')
    try {
      const result = await api.upload(file)
      const stats = result.run.stats
      notify(`已解析「${result.name}」，生成 ${result.requirement_count} 条需求候选（${modeLabels[result.run.mode as ExtractMode] || result.run.mode}）`)
      const notes = [...(result.parser.warnings || []), ...(stats.warnings || [])]
      if (notes.length) setNotice(notes.join('；'))
      await onChanged()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '上传失败')
    } finally {
      setUploading(false)
      if (input.current) input.current.value = ''
    }
  }
  const remove = async (item: DocumentSummary) => {
    if (!window.confirm(`确定删除「${item.name}」及其需求候选？此操作会同步删除检索索引。`)) return
    setError('')
    try {
      await api.deleteDocument(item.id)
      notify('文档、需求候选及检索索引已删除')
      await onChanged()
    } catch (reason) { setError(reason instanceof Error ? reason.message : '删除失败') }
  }
  return <div className="view-stack">
    <PageTitle title="文档中心" description="原始资料解析成带块编号、页码和坐标的 DocumentModel，每次抽取运行都可回查到块。重复内容按文件哈希拦截。" />
    <input ref={input} className="sr-only" type="file" accept=".txt,.md,.csv,.json,.pdf,.docx" onChange={event => upload(event.target.files?.[0])} aria-label="选择招标文档" />
    <button className={`upload-zone ${dragging ? 'dragging' : ''}`} disabled={uploading} onClick={() => input.current?.click()} onDragOver={event => { event.preventDefault(); setDragging(true) }} onDragLeave={() => setDragging(false)} onDrop={event => { event.preventDefault(); setDragging(false); upload(event.dataTransfer.files[0]) }}>
      {uploading ? <LoaderCircle className="spin" size={30} /> : <UploadCloud size={30} />}
      <strong>{uploading ? '正在解析、抽取并建立索引…' : '选择或拖入一份招标文件'}</strong>
      <span>TXT / Markdown / CSV / JSON / PDF / DOCX · 单文件不超过 12 MB</span>
      {uploading && <span className="timer" role="status">已用时 {elapsed} 秒{llmConfigured ? ' · 正在调用模型，大文件可能需要数分钟' : ''}</span>}
      <small>{llmConfigured ? '已配置模型：上传后会立即调用 LLM 抽取（会产生费用），扫描页只标记为需要 OCR' : 'LLM 未配置：当前只走规则通道；扫描页只会标记为需要 OCR，不会把空解析伪装成成功'}</small>
    </button>
    {error && <InlineError message={error} />}
    {notice && <div className="notice-line" role="status">{notice}</div>}
    <section className="panel document-list-panel">
      <div className="panel-heading"><div><span className="section-kicker">DOCUMENT REGISTRY</span><h2>已入库资料 <span className="count-label">{documents.length}</span></h2></div><span className="quiet-label">本地持久化 · 来源可回查</span></div>
      {documents.length === 0 ? <EmptyState title="还没有文档" detail="上传第一份资料后，需求候选会出现在评审工作台。" action={<button className="button button-primary" onClick={() => input.current?.click()}><FileUp size={16} /> 上传文档</button>} /> : <div className="document-list">
        {documents.map(item => <div className="document-row" key={item.id}>
          <span className="file-icon"><FileText size={20} /></span>
          <button className="document-name" onClick={() => onPreview(item.id)}><strong>{item.name}</strong><span>{item.sha256.slice(0, 12).toUpperCase()} · {formatBytes(item.size)} · {item.parser_version}{item.ocr_page_count > 0 ? ` · ${item.ocr_page_count} 页需 OCR` : ''}</span></button>
          <div className="document-stat"><strong>{item.page_count}</strong><span>解析页</span></div>
          <div className="document-stat"><strong>{item.requirement_count}</strong><span>需求候选</span></div>
          <div className="document-model"><span>{item.embedding_model}</span><small>{formatTime(item.created_at)}</small></div>
          <div className="row-actions"><button className="button button-quiet" onClick={() => onPreview(item.id)}>查看解析</button><button className="icon-button danger-button" onClick={() => remove(item)} aria-label={`删除 ${item.name}`}><Trash2 size={17} /></button></div>
        </div>)}
      </div>}
    </section>
  </div>
}
