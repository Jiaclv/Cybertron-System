import { useEffect, useState } from 'react'
import { Blocks, Check, Copy, Database, FileStack, KeyRound, Link2, LoaderCircle, Network, RefreshCw, Server, ShieldCheck, TestTube2 } from 'lucide-react'
import { api } from '../lib/api'
import type { EmbeddingInfo, ModuleInfo } from '../types'
import { InlineError, PageTitle } from './Ui'

const envTemplate = `CYBERTRON_EMBEDDING_PROVIDER=openai_compatible\nCYBERTRON_EMBEDDING_BASE_URL=https://your-endpoint.example/v1\nCYBERTRON_EMBEDDING_MODEL=your-embedding-model\nCYBERTRON_EMBEDDING_API_KEY=replace-with-your-key\nCYBERTRON_EMBEDDING_DIM=1024\nCYBERTRON_EMBEDDING_TIMEOUT=30`
const icons = [FileStack, Blocks, Network, Database, ShieldCheck, Link2]

interface Props {
  embedding: EmbeddingInfo
  notify: (message: string) => void
  onChanged: () => Promise<void>
}

export function Modules({ embedding, notify, onChanged }: Props) {
  const [modules, setModules] = useState<ModuleInfo[]>([])
  const [testing, setTesting] = useState(false)
  const [reindexing, setReindexing] = useState(false)
  const [testResult, setTestResult] = useState<{ dimension: number; elapsed_ms: number; sample: number[] } | null>(null)
  const [reindexResult, setReindexResult] = useState('')
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)
  useEffect(() => { api.modules().then(result => setModules(result.modules)).catch(reason => setError(reason.message)) }, [])
  const test = async () => {
    setTesting(true); setError(''); setTestResult(null)
    try { setTestResult(await api.testEmbedding()); notify('Embedding 实际调用成功') } catch (reason) { setError(reason instanceof Error ? reason.message : '测试失败') } finally { setTesting(false) }
  }
  const reindex = async () => {
    if (!window.confirm(`将使用 ${embedding.model} 为全部 ${embedding.indexed_requirements ?? '现有'} 条需求重新生成向量。外部 API 可能产生费用，是否继续？`)) return
    setReindexing(true); setError(''); setReindexResult('')
    try {
      const result = await api.reindex()
      setReindexResult(`已使用 ${result.model} 重建 ${result.count} 条索引 · ${result.elapsed_ms} ms`)
      await onChanged()
      notify(`向量索引已原子替换：${result.count} 条需求`)
    } catch (reason) { setError(reason instanceof Error ? reason.message : '索引重建失败') } finally { setReindexing(false) }
  }
  const copy = async () => {
    try { await navigator.clipboard.writeText(envTemplate); setCopied(true); notify('环境变量模板已复制'); window.setTimeout(() => setCopied(false), 2000) } catch { setError('浏览器未允许剪贴板访问，请手动复制配置模板。') }
  }
  return <div className="view-stack">
    <PageTitle title="模块与接入" description="每个能力都有独立边界与真实运行状态。Embedding 可替换，业务数据与检索排序不绑定某个模型厂商。" actions={<><button className="button button-secondary" onClick={reindex} disabled={reindexing || testing}>{reindexing ? <LoaderCircle className="spin" size={16} /> : <RefreshCw size={16} />} 重建当前模型索引</button><button className="button button-primary" onClick={test} disabled={testing || reindexing}>{testing ? <LoaderCircle className="spin" size={16} /> : <TestTube2 size={16} />} 测试当前 Embedding</button></>} />
    {error && <InlineError message={error} />}
    <section className="embedding-console">
      <div className="embedding-main"><div className="embedding-icon"><Server size={25} /></div><div><span className="section-kicker">EMBEDDING ADAPTER</span><h2>{embedding.model}</h2><p>{embedding.note}</p></div><span className={embedding.degraded ? 'provider-state degraded' : 'provider-state'}><span />{embedding.degraded ? '联调模式' : 'API 已配置'}</span></div>
      <div className="embedding-stats"><div><span>适配器</span><strong>{embedding.provider}</strong></div><div><span>向量维度</span><strong>{embedding.dimension}</strong></div><div><span>已索引需求</span><strong>{embedding.indexed_requirements ?? '—'}</strong></div><div><span>API 凭据</span><strong>{embedding.provider === 'local' ? '本地无需密钥' : embedding.api_key_configured ? '已配置 · 不回传' : '未配置'}</strong></div></div>
      {testResult && <div className="test-success" role="status"><Check size={17} /><strong>真实向量返回成功</strong><span>{testResult.dimension} 维 · {testResult.elapsed_ms} ms</span><code>[{testResult.sample.join(', ')} …]</code></div>}
      {reindexResult && <div className="test-success" role="status"><RefreshCw size={16} /><strong>{reindexResult}</strong><span>需求与评审状态未改变</span></div>}
    </section>
    <div className="module-layout">
      <section className="panel module-registry"><div className="panel-heading"><div><span className="section-kicker">MODULE REGISTRY</span><h2>能力模块</h2></div><span className="quiet-label">可独立替换</span></div><div className="module-list">{modules.map((item, index) => { const Icon = icons[index] || Blocks; return <div className="module-row" key={item.key}><span className="module-icon"><Icon size={19} /></span><div><div className="module-name"><strong>{item.name}</strong><span className={item.state === 'active' ? 'module-active' : 'module-planned'}>{item.state === 'active' ? '已启用' : '待接入'}</span></div><code>{item.implementation}</code><p>{item.boundary}</p></div></div> })}</div></section>
      <aside className="api-config"><div className="panel-heading"><div><span className="section-kicker">YOUR API / NEXT STEP</span><h2>接入您的 Embedding API</h2></div><KeyRound size={20} /></div><p>服务兼容 OpenAI <code>/embeddings</code> 请求格式。收到 API 后，只需在项目根目录创建 <code>.env</code> 并重启。</p><ol><li><span>1</span>填写服务地址与模型名称</li><li><span>2</span>配置密钥及真实返回维度</li><li><span>3</span>重启测试，再按需重建现有索引</li></ol><pre>{envTemplate}</pre><button className="button button-secondary full-width" onClick={copy}>{copied ? <Check size={16} /> : <Copy size={16} />}{copied ? '已复制模板' : '复制环境变量模板'}</button><small><ShieldCheck size={14} /> 密钥仅由本地服务读取，不进入浏览器响应或前端代码。</small></aside>
    </div>
    <div className="architecture-note"><Network size={19} /><p><strong>模型切换与业务数据解耦。</strong> 重建过程先完整获取新向量，再在一个事务中替换索引；需求、评审状态和来源证据保持不变。失败时不会静默退回其他模型。</p></div>
  </div>
}
