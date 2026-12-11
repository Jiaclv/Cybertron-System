"""候选抽取的统一接口：规则通道和 LLM 通道都产出同一种候选和结果，编排（extraction_runs）只面向这个接口。

规则实现是离线基线和召回安全网：它只把现有规则候选包成 RequirementCandidate，不扩充规则库。
LLM 实现是对 extract_with_llm 的薄封装：判定、校验门和去重仍然只在 llm_extraction 里做一次。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import ClassVar

from ..llm.base import LLMProvider
from .document_model import Block
from .extraction import RULES_VERSION, extract_rule_candidates, rule_hit_block_ids
from .llm_extraction import DEFAULT_UNIT_CHARS, PROMPT_VERSION, Parameter, Rejected, StandardRef, extract_with_llm


@dataclass
class RequirementCandidate:
    """一条通过校验的候选，规则和模型共用这一种结构。没有 confidence：模型自报的数字不当概率用。"""

    source: str
    block_ids: list[str]
    quote: str
    requirement_text: str
    mandatory: bool
    modality: str | None
    category: str
    discipline: str
    risk: str
    risk_type: str
    risk_reason: str
    parameters: list[dict]
    standards: list[dict]
    uncertainty_reason: str | None
    model: str | None
    prompt_version: str | None
    context: str | None
    page: int | None
    extraction_method: str
    needs_review: bool
    review_reason: str | None

    def as_record(self) -> dict:
        """编排和落库用的普通字典（深拷贝）：之后对记录的改动不影响这条候选。"""
        return asdict(self)


@dataclass
class ExtractorResult:
    """一次抽取实现的全部产出。ok、truncated、skipped_blocks 与 LLMExtractionResult 的同名属性含义相同。"""

    candidates: list[RequirementCandidate] = field(default_factory=list)
    hit_blocks: set[str] = field(default_factory=set)  # 规则：命中触发词的块；LLM：通过候选的引文覆盖的块
    verdicts: dict[str, str] = field(default_factory=dict)
    rejected: list[Rejected] = field(default_factory=list)  # 被校验门拒收的；规则实现恒为空
    model: str = ""
    prompt_version: str | None = None  # 产出这份结果的实现版本：规则是 RULES_VERSION，模型是 PROMPT_VERSION
    units: int = 0
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    elapsed_ms: int = 0
    errors: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.calls > 0 and not self.errors

    @property
    def truncated(self) -> bool:
        return bool(self.skipped)

    @property
    def skipped_blocks(self) -> set[str]:
        return {block_id for item in self.skipped for block_id in item["block_ids"]}


@dataclass
class ExtractionContext:
    """一次抽取的输入：文档的块、文档标识、单元字符上限，以及任务路径上的运行器（库级直接调用时为 None）。"""

    blocks: list[Block]
    document_id: str = ""
    document_name: str = ""
    max_chars: int = DEFAULT_UNIT_CHARS
    job: object | None = None


class CandidateExtractor(ABC):
    """候选抽取实现。name、version 写进运行记录和候选；needs_llm 说明这个实现没有模型能不能跑。"""

    name: ClassVar[str]
    version: ClassVar[str]
    needs_llm: ClassVar[bool]

    @abstractmethod
    def extract(self, context: ExtractionContext) -> ExtractorResult:
        raise NotImplementedError


class RuleExtractor(CandidateExtractor):
    """规则通道：候选来自 extract_rule_candidates，不给参数、标准和不确定原因，不经过校验门。"""

    name = "rules"
    version = RULES_VERSION
    needs_llm = False

    def extract(self, context: ExtractionContext) -> ExtractorResult:
        candidates = []
        for item in extract_rule_candidates(context.blocks):
            values = {key: value for key, value in item.items() if key != "confidence"}
            candidates.append(RequirementCandidate(
                **values, parameters=[], standards=[], uncertainty_reason=None, model=None, prompt_version=None, context=None, needs_review=False, review_reason=None,
            ))
        return ExtractorResult(candidates=candidates, hit_blocks=rule_hit_block_ids(context.blocks), model="", prompt_version=RULES_VERSION)


class LLMExtractor(CandidateExtractor):
    """模型通道：按单元调用模型，只留下通过校验门的建议。模型标注不确定的候选带着"需复核"标记。"""

    name = "llm"
    version = PROMPT_VERSION
    needs_llm = True

    def __init__(self, llm: LLMProvider) -> None:
        self.llm = llm

    def extract(self, context: ExtractionContext) -> ExtractorResult:
        result = extract_with_llm(context.blocks, self.llm, context.max_chars, job=context.job, document_name=context.document_name)
        candidates = []
        for item in result.accepted:
            raw, reason = item.raw, item.raw.uncertainty_reason
            candidates.append(RequirementCandidate(
                source="llm", block_ids=raw.block_ids, quote=raw.quote, requirement_text=raw.requirement_text,
                mandatory=raw.mandatory, modality=raw.modality, category=raw.category, discipline=raw.discipline, risk=raw.risk, risk_type=raw.risk_type, risk_reason=raw.risk_reason,
                parameters=[parameter.model_dump() for parameter in raw.parameters], standards=[standard.model_dump() for standard in raw.standards],
                uncertainty_reason=reason, model=result.model, prompt_version=PROMPT_VERSION, context=item.context, page=None,
                extraction_method=f"LLM 建议已通过校验 · {result.model} · {PROMPT_VERSION}",
                needs_review=bool(reason), review_reason=f"模型标注不确定：{reason}" if reason else None,
            ))
        return ExtractorResult(
            candidates=candidates, hit_blocks={block_id for item in result.accepted for block_id in item.raw.block_ids},
            verdicts=result.verdicts, rejected=result.rejected, model=result.model, prompt_version=PROMPT_VERSION,
            units=result.units, calls=result.calls, prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens, elapsed_ms=result.elapsed_ms,
            errors=result.errors, skipped=result.skipped,
        )


__all__ = ["CandidateExtractor", "ExtractionContext", "ExtractorResult", "LLMExtractor", "Parameter", "RequirementCandidate", "RuleExtractor", "StandardRef"]
