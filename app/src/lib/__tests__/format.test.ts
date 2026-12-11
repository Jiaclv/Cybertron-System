import { describe, expect, it } from 'vitest'
import { auditActionName, auditDetailText, evidenceRefLabel, formatAuditDetail, isAuditWarning, shortId, statusLabels } from '../format'

const detailOf = (value: unknown) => JSON.stringify(value)

describe('auditActionName', () => {
  it('names the six actions of the evidence and compliance work in Chinese', () => {
    expect(auditActionName('evidence_created')).toBe('证据已录入')
    expect(auditActionName('evidence_revoked')).toBe('证据已撤销')
    expect(auditActionName('compliance_suggestion_generated')).toBe('符合性建议已生成')
    expect(auditActionName('compliance_suggestion_accepted')).toBe('符合性建议已接受')
    expect(auditActionName('compliance_suggestion_rejected')).toBe('符合性建议已驳回')
    expect(auditActionName('compliance_suggestion_invalidated')).toBe('符合性建议已失效')
  })

  it('keeps the names of the existing actions and falls back for an unknown one', () => {
    expect(auditActionName('requirement_updated')).toBe('需求评审已更新')
    expect(auditActionName('analysis_job_created')).toBe('分析任务已创建')
    expect(auditActionName('candidate_rejected')).toBe('候选已驳回')
    expect(auditActionName('something_else')).toBe('需求评审已更新')
  })

  it('marks only the actions that did not go as planned with the warning colour', () => {
    for (const action of ['requirement_updated', 'candidate_accepted', 'analysis_job_failed']) expect(isAuditWarning(action)).toBe(true)
    // 证据撤销、建议驳回与失效是这一版新增的动作；总览的提醒色名单按计划不动。
    for (const action of ['evidence_created', 'evidence_revoked', 'compliance_suggestion_generated', 'compliance_suggestion_accepted', 'compliance_suggestion_rejected', 'compliance_suggestion_invalidated', 'document_ingested']) {
      expect(isAuditWarning(action), action).toBe(false)
    }
  })
})

describe('formatAuditDetail：任务事件按任务类型写', () => {
  it('keeps writing the mode of an extraction job', () => {
    expect(formatAuditDetail('analysis_job_created', detailOf({ job_id: 'a-b', job_type: 'extraction', mode: 'hybrid', model: 'fake-chat' }))).toBe('LLM + 规则安全网 · 模型 fake-chat')
    expect(formatAuditDetail('analysis_job_created', detailOf({ job_id: 'a-b', mode: 'rules', model: null }))).toBe('规则通道 · 无模型参与')
    expect(formatAuditDetail('analysis_job_created', detailOf({ job_id: 'a-b', job_type: 'extraction', mode: 'rules', retry_of_job_id: '11111111-aaaa', model: null }))).toBe('规则通道 · 无模型参与 · 用户在任务 11111111 结束后显式选择')
    expect(formatAuditDetail('analysis_job_failed', detailOf({ job_id: 'a-b', job_type: 'extraction', mode: 'llm', error_code: 'llm_call_failed', units_done: 2, units_total: 5 }))).toBe('仅 LLM · 模型调用失败 · 已处理 2 / 5 单元')
    // 旧记录的 detail 没有 job_type：仍然是抽取任务，写法不变。
    expect(formatAuditDetail('analysis_job_created', detailOf({ job_id: 'a-b', mode: 'llm', model: 'fake-chat' }))).toBe('仅 LLM · 模型 fake-chat')
  })

  // 符合性建议和检索重排的任务都是 mode=llm；写成"仅 LLM"会让人以为是抽取任务。
  it('names a compliance job and a rerank job instead of 仅 LLM', () => {
    expect(formatAuditDetail('analysis_job_created', detailOf({ job_id: 'a-b', job_type: 'compliance', mode: 'llm', requirement_id: 'r1', model: 'fake-chat' }))).toBe('符合性建议 · 模型 fake-chat')
    expect(formatAuditDetail('analysis_job_created', detailOf({ job_id: 'a-b', job_type: 'rerank', mode: 'llm', model: 'fake-chat' }))).toBe('检索重排 · 模型 fake-chat')
    expect(formatAuditDetail('analysis_job_created', detailOf({ job_id: 'a-b', job_type: 'compliance', mode: 'llm', model: null }))).toBe('符合性建议 · 无模型参与')
    // 勾了 LLM 重排是使用者多选的一次模型调用（审计 detail 里 rerank 为真）：写出来。
    expect(formatAuditDetail('analysis_job_created', detailOf({ job_id: 'a-b', job_type: 'compliance', mode: 'llm', rerank: true, model: 'fake-chat' }))).toBe('符合性建议（启用 LLM 重排） · 模型 fake-chat')
    expect(formatAuditDetail('analysis_job_created', detailOf({ job_id: 'a-b', job_type: 'compliance', mode: 'llm', rerank: false, model: 'fake-chat' }))).toBe('符合性建议 · 模型 fake-chat')
    // 别的任务类型带了 rerank 也不是这个意思，不写。
    expect(formatAuditDetail('analysis_job_created', detailOf({ job_id: 'a-b', job_type: 'rerank', mode: 'llm', rerank: true, model: 'fake-chat' }))).toBe('检索重排 · 模型 fake-chat')
  })

  // 这两类任务的 units_total 是计划的模型调用上限，不是单元数：写已经返回的调用次数，不写"已处理 x / y 单元"。
  it('writes the real number of model calls for a failed compliance or rerank job, never a unit count', () => {
    const compliance = formatAuditDetail('analysis_job_failed', detailOf({ job_id: 'a-b', job_type: 'compliance', mode: 'llm', error_code: 'llm_call_failed', error: 'x', units_done: 1, units_total: 2, llm_calls: 1 }))
    expect(compliance).toBe('符合性建议 · 模型调用失败 · 模型调用 1 次')
    expect(compliance).not.toContain('单元')
    expect(formatAuditDetail('analysis_job_failed', detailOf({ job_id: 'a-b', job_type: 'rerank', mode: 'llm', error_code: 'embedding_unavailable', units_done: 0, units_total: 1, llm_calls: 0 }))).toBe('检索重排 · 向量计算失败 · 模型调用 0 次')
    // detail 里没有调用数时不编一个。
    expect(formatAuditDetail('analysis_job_failed', detailOf({ job_id: 'a-b', job_type: 'rerank', mode: 'llm', error_code: 'internal_error', units_done: 0, units_total: 1 }))).toBe('检索重排 · 未预期的错误')
  })

  it('keeps the wording of cancelled and interrupted jobs', () => {
    expect(formatAuditDetail('analysis_job_cancelled', detailOf({ job_id: 'a-b', units_done: 0, units_total: 1 }))).toBe('用户取消 · 已处理 0 / 1 单元')
    expect(formatAuditDetail('analysis_job_interrupted', detailOf({ job_id: 'a-b', reason: 'service_restarted' }))).toBe('服务重启时被中断、未自动续跑（可以重试）')
  })

  // 复审第 8 条：这两类任务的 units_total 是计划的调用上限，"用户取消 · 已处理 0 / 2 单元"会让人以为处理了两个单元。
  it('writes the number of model calls for a cancelled compliance or rerank job, never a unit count', () => {
    const compliance = formatAuditDetail('analysis_job_cancelled', detailOf({ job_id: 'a-b', job_type: 'compliance', units_done: 0, units_total: 2, llm_calls: 1 }))
    expect(compliance).toBe('用户取消 · 模型调用 1 次')
    expect(compliance).not.toContain('单元')
    expect(formatAuditDetail('analysis_job_cancelled', detailOf({ job_id: 'a-b', job_type: 'rerank', units_done: 0, units_total: 1, llm_calls: 0 }))).toBe('用户取消 · 模型调用 0 次')
    // detail 里没有调用数时不编一个。
    expect(formatAuditDetail('analysis_job_cancelled', detailOf({ job_id: 'a-b', job_type: 'compliance', units_done: 0, units_total: 2 }))).toBe('用户取消')
    // 抽取任务照旧写单元数；取消审计不是 JSON 对象时原样显示。
    expect(formatAuditDetail('analysis_job_cancelled', detailOf({ job_id: 'a-b', job_type: 'extraction', units_done: 3, units_total: 8 }))).toBe('用户取消 · 已处理 3 / 8 单元')
    expect(formatAuditDetail('analysis_job_cancelled', '坏数据')).toBe('坏数据')
  })
})

describe('formatAuditDetail：证据', () => {
  it('names the kind and the title of a recorded evidence item', () => {
    expect(formatAuditDetail('evidence_created', detailOf({ evidence_id: 'e1', kind: 'product_data', title: 'S13-240 产品数据表' }))).toBe('产品资料「S13-240 产品数据表」已录入')
    expect(formatAuditDetail('evidence_created', detailOf({ evidence_id: 'e1', kind: 'price' }))).toBe('价格已录入')
    expect(formatAuditDetail('evidence_created', detailOf({ evidence_id: 'e1', kind: 'kind_never_seen' }))).toBe('kind_never_seen已录入')
  })

  it('gives the reason of a revocation, and says so when none was recorded', () => {
    expect(formatAuditDetail('evidence_revoked', detailOf({ evidence_id: 'e1', kind: 'price', reason: '报价已更新' }))).toBe('价格已撤销 · 原因：报价已更新')
    expect(formatAuditDetail('evidence_revoked', detailOf({ evidence_id: 'e1', kind: 'performance', reason: '' }))).toBe('性能已撤销')
  })
})

describe('formatAuditDetail：符合性建议', () => {
  it('says whether a generated suggestion passed the gate, and whether a model was called at all', () => {
    expect(formatAuditDetail('compliance_suggestion_generated', detailOf({ suggestion_id: 's1', job_id: 'j1', status: 'partial', validation_status: 'accepted', model: 'fake-chat' }))).toBe('符合性 部分符合 · 通过校验门 C · 模型 fake-chat')
    expect(formatAuditDetail('compliance_suggestion_generated', detailOf({ suggestion_id: 's1', job_id: 'j1', status: 'met', validation_status: 'rejected', model: 'fake-chat' }))).toBe('符合性 符合 · 被校验门 C 拒收 · 模型 fake-chat')
    expect(formatAuditDetail('compliance_suggestion_generated', detailOf({ suggestion_id: 's1', job_id: 'j1', status: 'unknown', validation_status: 'unknown_no_evidence', model: null }))).toBe('符合性 待判断 · 没有可用证据，未调用模型')
  })

  it('writes the compliance an acceptance produced', () => {
    expect(formatAuditDetail('compliance_suggestion_accepted', detailOf({ suggestion_id: 's1', status: 'partial', overrides: {}, note: '' }))).toBe('符合性 部分符合')
    expect(formatAuditDetail('compliance_suggestion_accepted', detailOf({ suggestion_id: 's1', status: 'unknown', overrides: {}, note: '证据不足，先挂起' }))).toBe('符合性 待判断 · 备注：证据不足，先挂起')
  })

  // 审计同时留着模型的原值和人工值：摘要写出人工改了哪几项。
  it('lists the fields a person overrode when accepting, as model value → human value', () => {
    const detail = detailOf({
      suggestion_id: 's1', status: 'gap', note: '范围不符',
      overrides: { status: ['partial', 'gap'], deviation: ['', '型号不适用'], clarifications: [['请澄清型号'], []], assumptions: [[], ['假设适用于 S13']] },
    })
    expect(formatAuditDetail('compliance_suggestion_accepted', detail)).toBe('符合性 存在偏差 · 人工修改 4 项：建议状态：部分符合 → 存在偏差；偏差：（空） → 型号不适用；澄清问题：1 项 → 0 项；假设：0 项 → 1 项 · 备注：范围不符')
  })

  it('mentions a cleared review flag and the suggestions an acceptance superseded', () => {
    expect(formatAuditDetail('compliance_suggestion_accepted', detailOf({ suggestion_id: 's1', status: 'partial', overrides: {}, cleared_review: '符合性结论依赖的证据已失效，请重新判断', superseded: ['s0'] })))
      .toBe('符合性 部分符合 · 已复核，清除标记 · 取代了此前已接受的 1 条建议')
  })

  it('gives the reason of a rejection and of an invalidation', () => {
    expect(formatAuditDetail('compliance_suggestion_rejected', detailOf({ suggestion_id: 's1', reason: '证据已过期' }))).toBe('建议已驳回 · 原因：证据已过期')
    expect(formatAuditDetail('compliance_suggestion_rejected', detailOf({ suggestion_id: 's1' }))).toBe('建议已驳回 · 原因：（没有记录原因）')
    expect(formatAuditDetail('compliance_suggestion_invalidated', detailOf({ suggestion_id: 's1', reason: '证据条目已撤销：报价更新' }))).toBe('所依赖的证据已失效 · 原因：证据条目已撤销：报价更新')
    expect(formatAuditDetail('compliance_suggestion_invalidated', detailOf({ suggestion_id: 's1' }))).toBe('所依赖的证据已失效')
  })

  // 复审第 3 条：审计只写"所依赖的证据已失效"，没说是哪一条证据。审计里记了 evidence_refs 时把它们写出来，与卡片上标出的条目对得上。
  it('names the evidence an invalidation is about when the audit records it', () => {
    expect(formatAuditDetail('compliance_suggestion_invalidated', detailOf({ suggestion_id: 's1', reason: '所引用的证据条目已撤销：数据表作废', evidence_refs: ['evidence:1a2b3c4d-0000-0000', 'requirement:9f8e7d6c-0000-0000'] })))
      .toBe('所依赖的证据已失效 · 原因：所引用的证据条目已撤销：数据表作废 · 证据：证据 1A2B3C4D、历史需求 REQ-9F8E7D6C')
    // 改动之前写下的审计没有 evidence_refs：写法不变。形状不对的条目忽略。
    expect(formatAuditDetail('compliance_suggestion_invalidated', detailOf({ suggestion_id: 's1', evidence_refs: [] }))).toBe('所依赖的证据已失效')
    expect(formatAuditDetail('compliance_suggestion_invalidated', detailOf({ suggestion_id: 's1', evidence_refs: 'evidence:1a2b' }))).toBe('所依赖的证据已失效')
    expect(formatAuditDetail('compliance_suggestion_invalidated', detailOf({ suggestion_id: 's1', evidence_refs: [null, 3, '', 'evidence:1a2b'] }))).toBe('所依赖的证据已失效 · 证据：证据 1A2B')
  })

  it('shows a detail that is not a JSON object as it is instead of failing', () => {
    for (const action of ['evidence_created', 'evidence_revoked', 'compliance_suggestion_generated', 'compliance_suggestion_accepted', 'compliance_suggestion_rejected', 'compliance_suggestion_invalidated']) {
      expect(formatAuditDetail(action, '不是 JSON'), action).toBe('不是 JSON')
      expect(formatAuditDetail(action, '[1, 2]'), action).toBe('[1, 2]')
    }
  })
})

describe('formatAuditDetail：需求评审', () => {
  it('keeps the existing wording of a review update, including the cleared review flag', () => {
    expect(formatAuditDetail('requirement_updated', detailOf({ compliance_status: 'partial', workflow_state: 'in_review' }))).toBe('符合性：部分符合 · 工作流：评审中')
    expect(formatAuditDetail('requirement_updated', detailOf({ owner: '王工', cleared_review: '原因' }))).toBe('负责人：王工 · 已复核，清除标记')
  })

  // 人工把符合性改成不同的值时，已接受的建议被取代；带着相同的值保存（抽屉每次保存都原样带符合性）不会有这个字段。
  it('counts the accepted suggestions a manual compliance change superseded instead of printing their ids', () => {
    expect(formatAuditDetail('requirement_updated', detailOf({ compliance_status: 'met', superseded_suggestions: ['s1', 's2'] }))).toBe('符合性：符合 · 取代了 2 条已接受的符合性建议')
    expect(formatAuditDetail('requirement_updated', detailOf({ compliance_status: 'partial', superseded_suggestions: [] }))).toBe('符合性：部分符合')
  })
})

describe('审计 detail 的读取与编号', () => {
  it('reads one text field out of an audit detail and returns null when it is missing or not a string', () => {
    expect(auditDetailText(detailOf({ reason: '证据已过期' }), 'reason')).toBe('证据已过期')
    expect(auditDetailText(detailOf({ reason: 3 }), 'reason')).toBeNull()
    expect(auditDetailText(detailOf({ note: 'x' }), 'reason')).toBeNull()
    expect(auditDetailText('坏数据', 'reason')).toBeNull()
  })

  it('shortens an id to its first block in upper case and leaves one that has no dash', () => {
    expect(shortId('abc12345-1111-2222')).toBe('ABC12345')
    expect(shortId('plain')).toBe('PLAIN')
  })

  it('writes an evidence reference as 证据 编号 or 历史需求 REQ-编号, and leaves any other spelling as it is', () => {
    expect(evidenceRefLabel('evidence:1a2b3c4d-1111-2222')).toBe('证据 1A2B3C4D')
    expect(evidenceRefLabel('requirement:9f8e7d6c-1111')).toBe('历史需求 REQ-9F8E7D6C')
    for (const ref of ['plain', 'evidence:', 'requirement:', 'other:1a2b']) {
      expect(evidenceRefLabel(ref), ref).toBe(ref)
    }
  })

  it('labels the four compliance statuses and the four workflow states', () => {
    expect([statusLabels.unknown, statusLabels.met, statusLabels.partial, statusLabels.gap]).toEqual(['待判断', '符合', '部分符合', '存在偏差'])
    expect([statusLabels.pending, statusLabels.in_review, statusLabels.approved, statusLabels.rejected]).toEqual(['待评审', '评审中', '已批准', '已驳回'])
  })
})
