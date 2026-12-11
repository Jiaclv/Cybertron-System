from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .services.llm_extraction import Parameter, StandardRef


ComplianceStatus = Literal["unknown", "met", "partial", "gap"]
WorkflowState = Literal["pending", "in_review", "approved", "rejected"]
ExtractMode = Literal["rules", "llm", "hybrid"]
EvidenceKind = Literal["product_data", "standard_clause", "price", "delivery", "regulation", "performance", "product_version"]
SuggestionItem = Annotated[str, Field(max_length=500)]


class RequirementPatch(BaseModel):
    """需求的部分修改：评审字段（原有）加候选字段。没声明的字段出现在请求体里就是 422——
    原文、块、来源这些证据字段由解析器和校验门决定，人不能改。

    字段不写表示不修改；显式写 null 同样是 422（modality、risk_reason 除外：null 是它们"没有"的写法）。
    否则 parameters、standards 会把字面的 null 写进库，读出来不是数组；mandatory、normalized_text 则会在保存时抛异常。
    """

    model_config = ConfigDict(extra="forbid")
    compliance_status: ComplianceStatus | None = None
    workflow_state: WorkflowState | None = None
    owner: str | None = Field(default=None, max_length=80)
    review_note: str | None = Field(default=None, max_length=2000)
    clear_review: bool | None = None
    normalized_text: str | None = Field(default=None, min_length=1, max_length=1000)
    category: str | None = None
    discipline: str | None = None
    mandatory: bool | None = None
    modality: str | None = Field(default=None, max_length=40)
    risk: str | None = None
    risk_type: str | None = None
    risk_reason: str | None = Field(default=None, max_length=500)
    parameters: list[Parameter] | None = None
    standards: list[StandardRef] | None = None

    @field_validator(
        "compliance_status", "workflow_state", "owner", "review_note", "clear_review", "normalized_text", "category", "discipline", "mandatory", "risk", "risk_type", "parameters", "standards",
        mode="before",
    )
    @classmethod
    def _refuse_null(cls, value):
        # 只对请求里带了的值生效：缺省值不经过校验器，所以"没写"仍然是 None（不修改）。
        if value is None:
            raise ValueError("不接受 null：不想修改就不要带这个字段")
        return value


class CandidateAccept(BaseModel):
    """接受候选：请求体可以是空对象，备注可选（只进审计，不覆盖评审意见）。"""

    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(default=None, max_length=2000)


class CandidateReject(BaseModel):
    """驳回候选：必须带原因。缺失或全是空白的原因由接口拒绝（422），原因只存在审计里。"""

    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=500)


def _stripped(value):
    """文字字段先去首尾空白再查长度：只有空白的标题、正文算没有内容（422）。"""
    return value.strip() if isinstance(value, str) else value


def _date_text(value):
    """证据的生效、失效日期：null 表示没有；否则必须恰好写成 YYYY-MM-DD（能通过 date.fromisoformat，并且就是它本身的标准写法）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("日期必须是 YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("日期必须是 YYYY-MM-DD") from None
    if parsed.isoformat() != value:
        raise ValueError("日期必须是 YYYY-MM-DD")
    return value


class EvidenceCreate(BaseModel):
    """录入证据条目。创建后不能修改，只能撤销，所以没有对应的修改请求体。

    scope 是适用范围（型号、项目、地区等）：去空白后键或值为空的项丢弃，最多 20 项，键不超过 40 字、值不超过 200 字。
    没有声明这个对象的字段出现在请求体里就是 422。
    """

    model_config = ConfigDict(extra="forbid")
    kind: EvidenceKind
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=4000)
    source_ref: str = Field(min_length=1, max_length=300)
    scope: dict[str, str] = Field(default_factory=dict)
    valid_from: str | None = None
    valid_until: str | None = None
    version: str = Field(default="1", min_length=1, max_length=40)

    @field_validator("title", "content", "source_ref", "version", mode="before")
    @classmethod
    def _strip(cls, value):
        return _stripped(value)

    @field_validator("valid_from", "valid_until", mode="before")
    @classmethod
    def _dates(cls, value):
        return _date_text(value)

    @field_validator("scope")
    @classmethod
    def _scope(cls, value: dict[str, str]) -> dict[str, str]:
        scope: dict[str, str] = {}
        for raw_key, raw_item in value.items():  # 去空白后键或值为空的项丢弃
            key, item = raw_key.strip(), raw_item.strip()
            if key and item:
                scope[key] = item
        if len(scope) > 20:
            raise ValueError("适用范围最多 20 项")
        for key, item in scope.items():
            if len(key) > 40:
                raise ValueError(f"适用范围的键不超过 40 字：{key[:40]}")
            if len(item) > 200:
                raise ValueError(f"适用范围的值不超过 200 字：{key}")
        return scope

    @model_validator(mode="after")
    def _dates_in_order(self):
        if self.valid_from and self.valid_until and self.valid_until < self.valid_from:
            raise ValueError("失效日期不得早于生效日期")
        return self


class EvidenceRevoke(BaseModel):
    """撤销证据：必须带原因。缺失或全是空白的原因由接口拒绝（422）。"""

    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=500)


class ComplianceSuggestionCreate(BaseModel):
    """发起符合性建议任务：rerank 为真时先让模型重排检索到的证据（多一次模型调用）。"""

    model_config = ConfigDict(extra="forbid")
    rerank: bool = False


class SuggestionAccept(BaseModel):
    """接受符合性建议。全部可选：带了就覆盖建议上的对应字段（这就是修改建议），不带表示保留模型的原值。

    status 必须是四个取值之一；clarifications、assumptions 各不超过 10 项、每项不超过 500 字，去掉首尾空白后为空的项丢弃。
    没有声明这个对象的字段出现在请求体里就是 422。
    """

    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(default=None, max_length=2000)
    status: ComplianceStatus | None = None
    deviation: str | None = Field(default=None, max_length=2000)
    clarifications: list[SuggestionItem] | None = Field(default=None, max_length=10)
    assumptions: list[SuggestionItem] | None = Field(default=None, max_length=10)

    @field_validator("clarifications", "assumptions", mode="before")
    @classmethod
    def _drop_blank_items(cls, value):
        if isinstance(value, list):
            return [item.strip() for item in value if isinstance(item, str) and item.strip()]
        return value


class SuggestionReject(BaseModel):
    """驳回符合性建议：必须带原因。缺失或全是空白的原因由接口拒绝（422），原因写进建议和审计。"""

    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=500)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    mode: Literal["hybrid", "lexical", "semantic"] = "hybrid"
    limit: int = Field(default=8, ge=1, le=30)
    # 为真时照常返回检索结果（202），另建一个重排任务在后台让模型重排它们。
    rerank: bool = False


class AnalysisJobCreate(BaseModel):
    document_id: str = Field(min_length=1)
    mode: ExtractMode
    retry_of_job_id: str | None = None


class RequirementOut(BaseModel):
    id: str
    document_id: str
    document_name: str
    source_locator: str
    original_text: str
    normalized_text: str
    category: str
    discipline: str
    mandatory: bool
    risk: str
    compliance_status: ComplianceStatus
    workflow_state: WorkflowState
    owner: str
    review_note: str
    revision: int
    extraction_method: str
    page: int | None = None
    block_ids: list[str] = []
    source: str = "rules"
    needs_review: bool = False
    review_reason: str | None = None
    modality: str | None = None
    risk_type: str | None = None
    risk_reason: str | None = None
    confidence: float | None = None
    model: str | None = None
    prompt_version: str | None = None


class SearchHit(BaseModel):
    requirement: RequirementOut
    score: float
    lexical_rank: int | None = None
    semantic_rank: int | None = None
    match_mode: str
