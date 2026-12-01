import { useEffect, useRef, useState } from 'react'
import { FileText, FileUp, LoaderCircle, Trash2, UploadCloud, X } from 'lucide-react'
import { api } from '../lib/api'
import type { DocumentDetail, DocumentSummary } from '../types'
import { formatBytes, formatTime } from '../lib/format'
import { EmptyState, InlineError, PageTitle, StatusBadge } from './Ui'

export function DocumentDialog({ id, onClose }: { id: string; onClose: () => void }) {
  const ref = useRef<HTMLDialogElement>(null)
  const [document, setDocument] = useState<DocumentDetail | null>(null)
  const [page, setPage] = useState(1)
  const [error, setError] = useState('')
  useEffect(() => {
    const dialog = ref.current
    dialog?.showModal()
    api.document(id).then(setDocument).catch(reason => setError(reason.message))
    return () => dialog?.close()
  }, [id])
  return <dialog ref={ref} className="document-dialog" aria-label="文档解析详情" onCancel={event => { event.preventDefault(); onClose() }} onClick={event => { if (event.target === ref.current) onClose() }}>
    <div className="document-dialog-card">
      <div className="dialog-header"><div><span className="section-kicker">SOURCE DOCUMENT</span><h2>{document?.name || '正在读取文档'}</h2></div><button className="icon-button" onClick={onClose} aria-label="关闭文档"><X size={20} /></button></div>
      {error && <InlineError message={error} />}
      {!document && !error && <div className="loading-block"><LoaderCircle className="spin" size={24} /> 正在读取原文与定位信息…</div>}
      {document && <div className="document-reader">
        <div className="page-tabs" aria-label="文档页面">{document.pages.map(item => <button key={item.page} className={page === item.page ? 'active' : ''} onClick={() => setPage(item.page)}>第 {item.page} 页</button>)}</div>
        <div className="source-page"><div className="source-page-meta"><span>解析文本 · 只读</span><span>{document.requirement_count} 条需求候选</span></div><pre>{document.pages.find(item => item.page === page)?.text}</pre></div>
        <aside className="document-requirements"><h3>本页候选</h3>{document.requirements.filter(item => item.source_locator.startsWith(`第 ${page} 页`)).map(item => <div className="mini-requirement" key={item.id}><span>{item.source_locator}</span><p>{item.original_text}</p><StatusBadge value={item.workflow_state} /></div>)}</aside>
      </div>}
    </div>
  </dialog>
}

interface Props {
  documents: DocumentSummary[]
  onPreview: (id: string) => void
  onChanged: () => Promise<void>
  notify: (message: string) => void
}

export function Documents({ documents, onPreview, onChanged, notify }: Props) {
  const input = useRef<HTMLInputElement>(null)
  const [uploading, setUploading] = useState(false)
  const [dragging, setDragging] = useState(false)
  const [error, setError] = useState('')
  const upload = async (file?: File) => {
    if (!file) return
    setUploading(true); setError('')
    try {
      const result = await api.upload(file)
      notify(`已解析「${result.name}」，生成 ${result.requirement_count} 条需求候选`)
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
    <PageTitle title="文档中心" description="原始资料、解析版本与需求候选一一对应。重复内容按文件哈希拦截，避免重复入库。" />
    <input ref={input} className="sr-only" type="file" accept=".txt,.md,.csv,.json,.pdf,.docx" onChange={event => upload(event.target.files?.[0])} aria-label="选择招标文档" />
    <button className={`upload-zone ${dragging ? 'dragging' : ''}`} disabled={uploading} onClick={() => input.current?.click()} onDragOver={event => { event.preventDefault(); setDragging(true) }} onDragLeave={() => setDragging(false)} onDrop={event => { event.preventDefault(); setDragging(false); upload(event.dataTransfer.files[0]) }}>
      {uploading ? <LoaderCircle className="spin" size={30} /> : <UploadCloud size={30} />}
      <strong>{uploading ? '正在解析并建立索引…' : '选择或拖入一份招标文件'}</strong>
      <span>TXT / Markdown / CSV / JSON / PDF / DOCX · 单文件不超过 12 MB</span>
      <small>扫描 PDF 需后续接入 OCR，当前不会将空解析伪装为成功</small>
    </button>
    {error && <InlineError message={error} />}
    <section className="panel document-list-panel">
      <div className="panel-heading"><div><span className="section-kicker">DOCUMENT REGISTRY</span><h2>已入库资料 <span className="count-label">{documents.length}</span></h2></div><span className="quiet-label">本地持久化 · 来源可回查</span></div>
      {documents.length === 0 ? <EmptyState title="还没有文档" detail="上传第一份资料后，需求候选会出现在评审工作台。" action={<button className="button button-primary" onClick={() => input.current?.click()}><FileUp size={16} /> 上传文档</button>} /> : <div className="document-list">
        {documents.map(item => <div className="document-row" key={item.id}>
          <span className="file-icon"><FileText size={20} /></span>
          <button className="document-name" onClick={() => onPreview(item.id)}><strong>{item.name}</strong><span>{item.sha256.slice(0, 12).toUpperCase()} · {formatBytes(item.size)}</span></button>
          <div className="document-stat"><strong>{item.page_count}</strong><span>解析页</span></div>
          <div className="document-stat"><strong>{item.requirement_count}</strong><span>需求候选</span></div>
          <div className="document-model"><span>{item.embedding_model}</span><small>{formatTime(item.created_at)}</small></div>
          <div className="row-actions"><button className="button button-quiet" onClick={() => onPreview(item.id)}>查看解析</button><button className="icon-button danger-button" onClick={() => remove(item)} aria-label={`删除 ${item.name}`}><Trash2 size={17} /></button></div>
        </div>)}
      </div>}
    </section>
  </div>
}
