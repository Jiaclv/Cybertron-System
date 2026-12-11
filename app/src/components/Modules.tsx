import { useEffect, useState } from 'react'
import { Blocks, Bot, Check, Copy, Database, FileStack, KeyRound, Link2, ListChecks, LoaderCircle, Network, RefreshCw, Server, ShieldCheck, TestTube2 } from 'lucide-react'
import { api } from '../lib/api'
import type { EmbeddingInfo, ExtractMode, LLMInfo, ModuleInfo } from '../types'
import { InlineError, PageTitle } from './Ui'

const embeddingEnv = `CYBERTRON_EMBEDDING_PROVIDER=openai_compatible\nCYBERTRON_EMBEDDING_BASE_URL=https://your-endpoint.example/v1\nCYBERTRON_EMBEDDING_MODEL=your-embedding-model\nCYBERTRON_EMBEDDING_API_KEY=replace-with-your-key\nCYBERTRON_EMBEDDING_DIM=1024\nCYBERTRON_EMBEDDING_TIMEOUT=30`
const llmEnv = `CYBERTRON_LLM_BASE_URL=https://your-endpoint.example/v1\nCYBERTRON_LLM_MODEL=your-chat-model\nCYBERTRON_LLM_API_KEY=replace-with-your-key\nCYBERTRON_LLM_JSON_MODE=json_object\nCYBERTRON_LLM_MAX_TOKENS=4096\nCYBERTRON_LLM_TIMEOUT=120`
const icons = [FileStack, ListChecks, Bot, ShieldCheck, Blocks, Network, Database, KeyRound, Link2]
const stateLabels: Record<string, string> = { active: '已启用', planned: '待接入', unconfigured: '未配置' }
const modeLabels: Record<ExtractMode, string> = { rules: '仅规则', llm: '仅 LLM', hybrid: 'LLM + 规则安全网' }

interface Props {
  embedding: EmbeddingInfo
  llm: LLMInfo
  notify: (message: string) => void
  onChanged: () => Promise<void>
}

export function Modules({ embedding, llm, notify, onChanged }: Props) {
  const [modules, setModules] = useState<ModuleInfo[]>([])
  const [testing, setTesting] = useState(false)
  const [reindexing, setReindexing] = useState(false)
  const [testResult, setTestResult] = useState<{ dimension: number; elapsed_ms: number; sample: number[] } | null>(null)
  const [reindexResult, setReindexResult] = useState('')
  const [testingLlm, setTestingLlm] = useState(false)
  const [llmResult, setLlmResult] = useState<{ elapsed_ms: number; reply: string; prompt_tokens: number; completion_tokens: number } | null>(null)
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)
  // 配置写错不算"未配置"：后端在 llm.error 里给出真正的原因，卡片照实写"配置有误"，不让人去重填本来已经填过的地址和模型名。
  // 这种状态下后端不报告凭据是否已设置，所以那一格不写"未配置"，留空。
  const llmMisconfigured = !llm.configured && Boolean(llm.error)
  const llmState = llm.configured ? 'API 已配置' : llmMisconfigured ? '配置有误' : '未配置模型'
  useEffect(() => { api.modules().then(result => setModules(result.modules)).catch(reason => setError(reason.message)) }, [])
  const test = async () => {
    setTesting(true); setError(''); setTestResult(null)
    try { setTestResult(await api.testEmbedding()); notify('Embedding 实际调用成功') } catch (reason) { setError(reason instanceof Error ? reason.message : '测试失败') } finally { setTesting(false) }
  }
  const testLlm = async () => {
    setTestingLlm(true); setError(''); setLlmResult(null)
    try { setLlmResult(await api.testLlm()); notify('LLM 实际调用成功') } catch (reason) { setError(reason instanceof Error ? reason.message : '测试失败') } finally { setTestingLlm(false) }
  }
  const reindex = async () => {
    // 需求和未撤销的证据条目都重建：接口分别返回两者的条数（没有证据时只写需求）。
    if (!window.confirm(`将使用 ${embedding.model} 为全部 ${embedding.indexed_requirements ?? '现有'} 条需求和未撤销的证据条目重新生成向量。外部 API 可能产生费用，是否继续？`)) return
    setReindexing(true); setError(''); setReindexResult('')
    try {
      const result = await api.reindex()
      const evidence = result.evidence_count > 0 ? `、${result.evidence_count} 条证据` : ''
      setReindexResult(`已使用 ${result.model} 重建 ${result.count} 条需求${evidence}的索引 · ${result.elapsed_ms} ms`)
      await onChanged()
      notify(`向量索引已原子替换：${result.count} 条需求${evidence}`)
    } catch (reason) { setError(reason instanceof Error ? reason.message : '索引重建失败') } finally { setReindexing(false) }
  }
  const copy = async () => {
    try { await navigator.clipboard.writeText(`${embeddingEnv}\n\n${llmEnv}`); setCopied(true); notify('环境变量模板已复制'); window.setTimeout(() => setCopied(false), 2000) } catch { setError('浏览器未允许剪贴板访问，请手动复制配置模板。') }
  }
  return <div className="view-stack">
    <PageTitle title="模块与接入" description="LLM 负责理解，确定性系统负责治理：解析器给出块与坐标，校验门拦截编造证据，评审与审计不交给模型。" actions={<><button className="button button-secondary" onClick={reindex} disabled={reindexing || testing || testingLlm}>{reindexing ? <LoaderCircle className="spin" size={16} /> : <RefreshCw size={16} />} 重建当前模型索引</button><button className="button button-secondary" onClick={test} disabled={testing || reindexing || testingLlm}>{testing ? <LoaderCircle className="spin" size={16} /> : <TestTube2 size={16} />} 测试当前 Embedding</button><button className="button button-primary" onClick={testLlm} disabled={testingLlm || testing || reindexing}>{testingLlm ? <LoaderCircle className="spin" size={16} /> : <TestTube2 size={16} />} 测试当前 LLM</button></>} />
    {error && <InlineError message={error} />}
    <section className="embedding-console">
      <div className="embedding-main"><div className="embedding-icon"><Bot size={25} /></div><div><span className="section-kicker">LLM ADAPTER</span><h2>{llm.model || (llmMisconfigured ? '模型配置有误' : '未配置模型')}</h2><p>{llm.error || llm.note}</p></div><span className={llm.configured ? 'provider-state' : 'provider-state degraded'}><span />{llmState}</span></div>
      <div className="embedding-stats"><div><span>适配器</span><strong>{llm.provider || '—'}</strong></div><div><span>默认抽取模式</span><strong>{modeLabels[llm.default_mode ?? 'hybrid']}</strong></div><div><span>JSON 模式</span><strong>{llm.json_mode || '—'}</strong></div><div><span>API 凭据</span><strong>{llm.configured ? llm.api_key_configured ? '已配置 · 不回传' : '未设置（本地模型可留空）' : llmMisconfigured ? '—' : '未配置'}</strong></div></div>
      {llmResult && <div className="test-success" role="status"><Check size={17} /><strong>真实调用成功</strong><span>{llmResult.elapsed_ms} ms · {llmResult.prompt_tokens + llmResult.completion_tokens} token</span><code>{llmResult.reply}</code></div>}
    </section>
    <section className="embedding-console">
      <div className="embedding-main"><div className="embedding-icon"><Server size={25} /></div><div><span className="section-kicker">EMBEDDING ADAPTER</span><h2>{embedding.model}</h2><p>{embedding.note}</p></div><span className={embedding.degraded ? 'provider-state degraded' : 'provider-state'}><span />{embedding.degraded ? '联调模式' : 'API 已配置'}</span></div>
      <div className="embedding-stats"><div><span>适配器</span><strong>{embedding.provider}</strong></div><div><span>向量维度</span><strong>{embedding.dimension}</strong></div><div><span>已索引需求</span><strong>{embedding.indexed_requirements ?? '—'}</strong></div><div><span>API 凭据</span><strong>{embedding.provider === 'local' ? '本地无需密钥' : embedding.api_key_configured ? '已配置 · 不回传' : '未配置'}</strong></div></div>
      {testResult && <div className="test-success" role="status"><Check size={17} /><strong>真实向量返回成功</strong><span>{testResult.dimension} 维 · {testResult.elapsed_ms} ms</span><code>[{testResult.sample.join(', ')} …]</code></div>}
      {reindexResult && <div className="test-success" role="status"><RefreshCw size={16} /><strong>{reindexResult}</strong><span>需求与评审状态未改变</span></div>}
    </section>
    <div className="module-layout">
      <section className="panel module-registry"><div className="panel-heading"><div><span className="section-kicker">MODULE REGISTRY</span><h2>能力模块</h2></div><span className="quiet-label">可独立替换</span></div><div className="module-list">{modules.map((item, index) => { const Icon = icons[index] || Blocks; return <div className="module-row" key={item.key}><span className="module-icon"><Icon size={19} /></span><div><div className="module-name"><strong>{item.name}</strong><span className={item.state === 'active' ? 'module-active' : item.state === 'unconfigured' ? 'module-unconfigured' : 'module-planned'}>{stateLabels[item.state] || item.state}</span></div><code>{item.implementation}</code><p>{item.boundary}</p></div></div> })}</div></section>
      <aside className="api-config"><div className="panel-heading"><div><span className="section-kicker">YOUR API / NEXT STEP</span><h2>接入 Embedding 与 LLM</h2></div><KeyRound size={20} /></div><p>两项都兼容 OpenAI 请求格式（<code>/embeddings</code> 与 <code>/chat/completions</code>）。在项目根目录创建 <code>.env</code> 并重启即可，密钥只由本地后端读取。</p><ol><li><span>1</span>填写服务地址与模型名称</li><li><span>2</span>配置密钥；本地部署模型可留空</li><li><span>3</span>重启后分别测试，再按需重建索引或重新抽取</li></ol><h3>Embedding</h3><pre>{embeddingEnv}</pre><h3>LLM</h3><pre>{llmEnv}</pre><button className="button button-secondary full-width" onClick={copy}>{copied ? <Check size={16} /> : <Copy size={16} />}{copied ? '已复制模板' : '复制环境变量模板'}</button><small><ShieldCheck size={14} /> 招标文件会作为待分析数据发送给所配置的模型服务；使用外部 API 前请确认客户保密要求。</small></aside>
    </div>
    <div className="architecture-note"><Network size={19} /><p><strong>模型可替换，事实底座不动。</strong> 重建索引时先完整获取新向量再在一个事务中替换；重新抽取只新增候选，不改已有人工评审；LLM 建议必须通过校验门（块 ID、逐字引文、数值回查、参数与标准号回查、标签枚举）才会进入评审界面；符合性建议还要过门 C（证据 ID 在候选里且适用、有结论必有证据），被拒收的照样留档，但永远不能被接受。</p></div>
  </div>
}
