"""候选抽取的统一接口：规则实现和模型实现产出同一种候选与结果。

模型实现只是 extract_with_llm 的薄封装：判定、校验门和去重只在 llm_extraction 里做一次，这里核对它与直接调用的结果一致。
规则实现只把现有规则候选包成 RequirementCandidate，不扩充规则库，也不经过校验门。
"""
from __future__ import annotations

import dataclasses

import pytest

from server.llm.base import LLMError
from server.services import extractors, llm_extraction
from server.services.document_model import Block
from server.services.extraction import RULES_VERSION, extract_rule_candidates, rule_hit_block_ids
from server.services.extractors import CandidateExtractor, ExtractionContext, ExtractorResult, LLMExtractor, Parameter, RequirementCandidate, RuleExtractor, StandardRef
from fakes import FakeLLM, requirement, verdicts_for

A = "投标人应提供完整的型式试验报告和例行试验报告。"
B = "质保期为投运之日起 24 个月。"
C = "短路阻抗：12 %（允许偏差 ± 5 %），应符合 GB 1094.1-2013 的要求。"
BLOCKS = [Block("p1", 1, 3, "paragraph", A), Block("p2", 2, 3, "paragraph", B), Block("p3", 3, 3, "paragraph", C)]
PARAMETER = {"name": "短路阻抗", "value": "12", "unit": "%", "comparator": "=", "tolerance": "± 5 %"}
STANDARD = {"code": "GB 1094.1-2013"}
REASON = "原文没有说明试验的条件"


def script(user: str) -> dict:
    """两条通过（一条带参数、标准号和不确定原因），三条被校验门拒收。"""
    return {"verdicts": verdicts_for(user), "requirements": [
        requirement("p1", A, mandatory=True, modality="应", category="文件与资料", discipline="绝缘与试验", risk="medium", risk_reason="试验报告缺失影响验收"),
        requirement("blk9999", A),  # 块 ID 不在单元里
        requirement("p2", A),  # 引文不在所引块
        requirement("p3", C, text="短路阻抗为 12 %，允许偏差 ± 10 %。"),  # 容差被改：数值不在原文
        requirement("p3", C, text="短路阻抗为 12 %，允许偏差 ± 5 %。", parameters=[PARAMETER], standards=[STANDARD], uncertainty_reason=REASON),
    ]}


def test_rule_and_llm_extractors_return_the_same_kind_of_result():
    context = ExtractionContext(BLOCKS)
    rules, model = RuleExtractor().extract(context), LLMExtractor(FakeLLM(script)).extract(context)
    assert isinstance(rules, ExtractorResult) and isinstance(model, ExtractorResult)
    assert isinstance(RuleExtractor(), CandidateExtractor) and isinstance(LLMExtractor(FakeLLM(script)), CandidateExtractor)
    assert all(isinstance(item, RequirementCandidate) for item in [*rules.candidates, *model.candidates])
    with pytest.raises(TypeError):
        CandidateExtractor(context)  # 抽象类：只通过两个实现来用


def test_rule_extractor_only_wraps_the_existing_rule_candidates():
    context = ExtractionContext(BLOCKS, "doc-1", "规范.txt", max_chars=40)
    result = RuleExtractor().extract(context)
    existing = extract_rule_candidates(BLOCKS)
    assert result.candidates and len(result.candidates) == len(existing)
    extras = {"parameters": [], "standards": [], "uncertainty_reason": None, "model": None, "prompt_version": None, "context": None, "needs_review": False, "review_reason": None}
    for candidate, source in zip(result.candidates, existing, strict=True):
        assert candidate.as_record() == {key: value for key, value in source.items() if key != "confidence"} | extras
        assert candidate.source == "rules" and candidate.extraction_method == source["extraction_method"]
    assert result.hit_blocks == rule_hit_block_ids(BLOCKS) and result.rejected == []  # 规则候选不经过校验门：永远没有拒收
    assert (result.model, result.prompt_version, result.units, result.calls, result.verdicts, result.errors, result.skipped) == ("", RULES_VERSION, 0, 0, {}, [], [])


def test_llm_extractor_matches_a_direct_call_to_extract_with_llm():
    context = ExtractionContext(BLOCKS, "doc-1", "规范.txt")
    fake, reference = FakeLLM(script), FakeLLM(script)
    result = LLMExtractor(fake).extract(context)
    direct = llm_extraction.extract_with_llm(BLOCKS, reference, context.max_chars, job=context.job, document_name=context.document_name)
    assert fake.calls == reference.calls and fake.calls[0].startswith("【文档】规范.txt\n")  # 文档标识原样传到消息里
    assert [(item.block_ids, item.quote, item.requirement_text, item.mandatory, item.modality, item.category, item.discipline, item.risk, item.risk_type, item.risk_reason, item.context) for item in result.candidates] == [
        (item.raw.block_ids, item.raw.quote, item.raw.requirement_text, item.raw.mandatory, item.raw.modality, item.raw.category, item.raw.discipline, item.raw.risk, item.raw.risk_type, item.raw.risk_reason, item.context)
        for item in direct.accepted
    ]
    assert result.candidates[0].as_record() == {
        "source": "llm", "block_ids": ["p1"], "quote": A, "requirement_text": A, "mandatory": True, "modality": "应", "category": "文件与资料", "discipline": "绝缘与试验", "risk": "medium", "risk_type": "无", "risk_reason": "试验报告缺失影响验收",
        "parameters": [], "standards": [], "uncertainty_reason": None, "model": "fake-model", "prompt_version": "extract-v2", "context": "", "page": None,
        "extraction_method": "LLM 建议已通过校验 · fake-model · extract-v2", "needs_review": False, "review_reason": None,
    }
    assert result.candidates[1].as_record() == {
        "source": "llm", "block_ids": ["p3"], "quote": C, "requirement_text": "短路阻抗为 12 %，允许偏差 ± 5 %。", "mandatory": False, "modality": None, "category": "性能参数", "discipline": "电磁与损耗", "risk": "low", "risk_type": "无", "risk_reason": "",
        "parameters": [PARAMETER], "standards": [STANDARD], "uncertainty_reason": REASON, "model": "fake-model", "prompt_version": "extract-v2", "context": "", "page": None,
        "extraction_method": "LLM 建议已通过校验 · fake-model · extract-v2", "needs_review": True, "review_reason": f"模型标注不确定：{REASON}",
    }
    assert [(item.raw, item.errors, item.unit_index) for item in result.rejected] == [(item.raw, item.errors, item.unit_index) for item in direct.rejected]
    assert [item.errors for item in result.rejected] == [["unknown_block_id: blk9999"], ["quote_not_in_source"], ["number_not_in_source: 10"]]
    assert "confidence" not in [key for item in result.rejected for key in item.raw]  # 拒收的原始输出里也不再要求 confidence
    assert (result.model, result.prompt_version, result.units, result.calls, result.prompt_tokens, result.completion_tokens) == (direct.model, llm_extraction.PROMPT_VERSION, direct.units, direct.calls, direct.prompt_tokens, direct.completion_tokens)
    assert result.elapsed_ms >= 0  # 耗时是各自实测的，只核对带出来了
    assert (result.verdicts, result.hit_blocks, result.errors, result.skipped) == (direct.verdicts, {"p1", "p3"}, [], [])
    assert result.ok is True and result.truncated is False and result.skipped_blocks == set()


class _Runner:
    """任务路径的运行器替身：记下交给它的单元，串行调用后返回判定结果。"""

    def __init__(self) -> None:
        self.units = []

    def run_units(self, units, call):
        self.units = units
        return [llm_extraction.judge_unit(unit, call(unit)) for unit in units]


def test_llm_extractor_passes_the_unit_limit_and_the_job_runner_through():
    runner = _Runner()
    context = ExtractionContext(BLOCKS, "doc-1", "规范.txt", max_chars=40, job=runner)
    result = LLMExtractor(FakeLLM(script)).extract(context)
    direct = llm_extraction.extract_with_llm(BLOCKS, FakeLLM(script), 40, document_name="规范.txt")
    assert len(runner.units) == result.units == direct.units == 5  # 单元字符上限原样传下去：长块被拆开，单元比块多
    assert len({unit.index for unit in runner.units}) == 5 and result.calls == 5
    assert {unit.document_name for unit in runner.units} == {"规范.txt"} and result.ok is True
    failing = LLMExtractor(FakeLLM(lambda user: (_ for _ in ()).throw(LLMError("模型服务返回 503"))))
    assert failing.extract(ExtractionContext(BLOCKS)).errors == llm_extraction.extract_with_llm(BLOCKS, FakeLLM(lambda user: (_ for _ in ()).throw(LLMError("模型服务返回 503")))).errors == [
        {"unit": 0, "error": "模型服务返回 503", "block_ids": ["p1", "p2", "p3"]},
    ]


def test_only_a_real_uncertainty_reason_flags_the_candidate_for_review():
    blanks = lambda user: {"verdicts": verdicts_for(user), "requirements": [requirement("p1", A, uncertainty_reason="   "), requirement("p2", B, uncertainty_reason=None)]}  # noqa: E731
    candidates = LLMExtractor(FakeLLM(blanks)).extract(ExtractionContext(BLOCKS)).candidates
    assert [(item.uncertainty_reason, item.needs_review, item.review_reason) for item in candidates] == [(None, False, None), (None, False, None)]


def test_extractor_names_versions_and_re_exported_models():
    assert (RuleExtractor.name, RuleExtractor.version, RuleExtractor.needs_llm) == ("rules", RULES_VERSION, False)
    assert (LLMExtractor.name, LLMExtractor.version, LLMExtractor.needs_llm) == ("llm", llm_extraction.PROMPT_VERSION, True)
    assert (llm_extraction.PROMPT_VERSION, RULES_VERSION) == ("extract-v2", "rules-v2")
    assert Parameter is llm_extraction.Parameter and StandardRef is llm_extraction.StandardRef
    assert "confidence" not in [field.name for field in dataclasses.fields(RequirementCandidate)]
    assert [field.name for field in dataclasses.fields(ExtractorResult)] == [
        "candidates", "hit_blocks", "verdicts", "rejected", "model", "prompt_version", "units", "calls", "prompt_tokens", "completion_tokens", "elapsed_ms", "errors", "skipped",
    ]
    assert set(extractors.__all__) == {"CandidateExtractor", "ExtractionContext", "ExtractorResult", "LLMExtractor", "Parameter", "RequirementCandidate", "RuleExtractor", "StandardRef"}


def test_as_record_is_a_plain_deep_copy_without_confidence():
    candidate = LLMExtractor(FakeLLM(script)).extract(ExtractionContext(BLOCKS)).candidates[1]
    record = candidate.as_record()
    assert record == dataclasses.asdict(candidate) and type(record) is dict and type(record["parameters"][0]) is dict and type(record["block_ids"]) is list
    record["parameters"].append({"name": "改坏了"})
    record["block_ids"].append("p9")
    assert candidate.parameters == [PARAMETER] and candidate.block_ids == ["p3"]  # 记录是深拷贝：编排改动记录不影响候选本身
