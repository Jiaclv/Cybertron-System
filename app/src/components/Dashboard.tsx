import { ArrowRight, CheckCircle2, CircleAlert, FileUp, GitBranch, ListChecks, ShieldAlert } from 'lucide-react'
import type { DashboardData, Requirement, ViewKey } from '../types'
import { formatAuditDetail, formatTime } from '../lib/format'
import { PageTitle, RiskBadge } from './Ui'

interface Props {
  data: DashboardData
  highRisk: Requirement[]
  onNavigate: (view: ViewKey) => void
  onSelectRequirement: (item: Requirement) => void
}

export function Dashboard({ data, highRisk, onNavigate, onSelectRequirement }: Props) {
  const total = data.stats.total || 1
  const metrics = [
    { label: '需求候选', value: data.stats.total, detail: `${data.documents} 份文档已结构化 · ${data.stats.llm_sourced} 条来自 LLM`, icon: ListChecks },
    { label: '强制义务', value: data.stats.mandatory, detail: `${Math.round(data.stats.mandatory / total * 100)}% 的候选为强制项`, icon: CheckCircle2 },
    { label: '高风险关注', value: data.stats.high_risk, detail: '人身、合同、交付、合规等风险归因', icon: ShieldAlert },
    { label: '已批准', value: data.stats.approved, detail: `${data.stats.needs_review} 条需复核 · ${data.stats.unknown} 条待判断`, icon: CheckCircle2 },
  ]
  return <div className="view-stack dashboard-view">
    <PageTitle title="让每一条承诺，都能回到原文。" description="从复杂招标资料到可评审、可追踪的工程需求：LLM 负责理解，确定性系统负责治理，AI 建议与正式承诺分开管理。" actions={<>
      <button className="button button-secondary" onClick={() => onNavigate('requirements')}>进入评审 <ArrowRight size={16} /></button>
      <button className="button button-primary" onClick={() => onNavigate('documents')}><FileUp size={16} /> 导入招标文件</button>
    </>} />

    <div className="sample-notice"><span>演示环境</span><p>当前内容来自内置的变压器出口投标样例（中英各一份），用于验证完整工作流，不代表真实客户数据。</p></div>

    <section className="metric-grid" aria-label="项目关键指标">
      {metrics.map(metric => { const Icon = metric.icon; return <div className="metric" key={metric.label}>
        <div className="metric-label"><span>{metric.label}</span><Icon size={17} /></div>
        <strong>{metric.value.toString().padStart(2, '0')}</strong>
        <p>{metric.detail}</p>
      </div> })}
    </section>

    <div className="dashboard-grid">
      <section className="panel discipline-panel">
        <div className="panel-heading"><div><span className="section-kicker">DISCIPLINE MATRIX</span><h2>需求专业分布</h2></div><button className="text-button" onClick={() => onNavigate('requirements')}>查看矩阵 <ArrowRight size={15} /></button></div>
        <div className="discipline-chart">
          {data.disciplines.map(item => <div className="bar-row" key={item.name}>
            <div><span>{item.name}</span><strong>{item.value}</strong></div>
            <div className="bar-track"><span style={{ width: `${Math.max(8, item.value / Math.max(...data.disciplines.map(d => d.value)) * 100)}%` }} /></div>
          </div>)}
        </div>
        <div className="chart-foot"><span>规则或 LLM 分类 · 变压器域标签集（草稿，待工厂确认）</span><span>共 {data.stats.total} 条</span></div>
      </section>
      <section className="panel risk-panel">
        <div className="panel-heading"><div><span className="section-kicker">REVIEW QUEUE</span><h2>优先复核</h2></div><CircleAlert size={20} /></div>
        <div className="risk-list">
          {highRisk.slice(0, 4).map(item => <button key={item.id} className="risk-item" onClick={() => onSelectRequirement(item)}>
            <div><RiskBadge value={item.risk} /><span>{item.discipline}</span></div>
            <p>{item.original_text}</p>
            <small>{item.source_locator}</small>
          </button>)}
        </div>
      </section>
    </div>

    <section className="pipeline-section">
      <div className="panel-heading"><div><span className="section-kicker">CONTROLLED PIPELINE</span><h2>可重放的处理链</h2></div><span className="quiet-label">事实、建议与审批分离</span></div>
      <div className="pipeline">
        {[['文档解析', 'BLOCK ID + 坐标'], ['LLM + 规则抽取', '逐块判定'], ['校验门 A/B', '引文 · 数值 · 标签'], ['人工评审', '模块已启用'], ['Polarion', '连接器待接入']].map(([label, hint], index) => <div className="pipeline-node" key={label}>
          <span>{index + 1}</span><div><strong>{label}</strong><small>{hint}</small></div>
          {index < 4 && <GitBranch size={16} aria-hidden="true" />}
        </div>)}
      </div>
    </section>

    <section className="activity-section">
      <div className="panel-heading"><div><span className="section-kicker">AUDIT TRAIL</span><h2>最近活动</h2></div></div>
      <div className="activity-list">
        {data.audits.map(event => <div className="activity-row" key={event.id}>
          <span className={`activity-icon ${event.action === 'requirement_updated' ? 'updated' : ''}`}><ListChecks size={15} /></span>
          <div><strong>{event.action === 'document_ingested' ? '文档完成结构化' : event.action === 'document_deleted' ? '文档已删除' : event.action === 'embedding_reindexed' ? '向量索引已重建' : event.action === 'extraction_run' ? '抽取运行' : '需求评审已更新'}</strong><p>{formatAuditDetail(event.action, event.detail)}</p></div>
          <time>{formatTime(event.created_at)}</time>
        </div>)}
      </div>
    </section>
  </div>
}
