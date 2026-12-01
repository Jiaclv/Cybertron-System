from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


ComplianceStatus = Literal["unknown", "met", "partial", "gap"]
WorkflowState = Literal["pending", "in_review", "approved", "rejected"]
ExtractMode = Literal["rules", "llm", "hybrid"]


class RequirementPatch(BaseModel):
    compliance_status: ComplianceStatus | None = None
    workflow_state: WorkflowState | None = None
    owner: str | None = Field(default=None, max_length=80)
    review_note: str | None = Field(default=None, max_length=2000)
    clear_review: bool | None = None


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    mode: Literal["hybrid", "lexical", "semantic"] = "hybrid"
    limit: int = Field(default=8, ge=1, le=30)


class ExtractRequest(BaseModel):
    mode: ExtractMode = "hybrid"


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
