"""规则通道 v2：在 DocumentModel 的块上做确定性候选抽取。

两个用途：没有 LLM 时的候选来源，以及有 LLM 时的召回安全网——规则命中而 LLM 未覆盖的块进人工队列。
旧版逐"视觉行"匹配且只认中文触发词；这里按块取句，中英双语，长片段拆句而不是丢弃。
"""
from __future__ import annotations

import re

from ..taxonomy import classify_by_keywords
from .document_model import Block

RULES_VERSION = "rules-v2"

# 排除"供应/应用/响应/感应/应力/应变/应急"等常见误命中后的"应"；"应当/应该/应能/应给出"仍视为强制表达。
YING = re.compile(r"(?<![供适相对效照响呼感热内顺接])应(?![用答变急酬许允战考征聘景运接力付])")
TRIGGERS_CN = ("必须", "须", "不得", "严禁", "需要", "不低于", "不超过", "至少", "满足", "符合", "支持", "提供", "具备", "遵循", "按照", "禁止", "不应", "不允许", "宜")
TRIGGERS_EN = re.compile(
    r"\b(?:shall|must|should|is\s+required|are\s+required|required\s+to|required|in\s+accordance\s+with|compl(?:y|ies|iance)\s+with|not\s+exceed|not\s+be\s+less\s+than|not\s+be\s+greater\s+than|at\s+least|no\s+more\s+than|be\s+provided|will\s+be)\b",
    re.I,
)
MANDATORY_CN = ("必须", "须", "不得", "严禁", "不低于", "不超过", "至少", "满足", "符合", "禁止", "不应", "不允许")
MANDATORY_EN = re.compile(r"\b(?:shall|must|is\s+required|are\s+required|required\s+to|shall\s+not|must\s+not)\b", re.I)
SENTENCE_SPLIT = re.compile(r"(?<=[。；;！!？?])\s*|(?<=[.])\s+(?=[A-Z0-9(\"'“])")
MAX_FRAGMENT = 400


def has_trigger(text: str) -> bool:
    return YING.search(text) is not None or any(word in text for word in TRIGGERS_CN) or TRIGGERS_EN.search(text) is not None


def modality_evidence(text: str) -> str | None:
    match = YING.search(text)
    if match:
        return "应"
    for word in MANDATORY_CN:
        if word in text:
            return word
    match = MANDATORY_EN.search(text)
    return match.group(0).lower() if match else None


def is_mandatory(text: str) -> bool:
    return modality_evidence(text) is not None


def _too_short(text: str) -> bool:
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    return len(text) < (4 if cjk else 8)


def split_fragments(block: Block) -> list[str]:
    if block.table:
        return [" | ".join(cell for cell in row if cell) for row in block.table["rows"] if any(cell for cell in row)]
    fragments = [re.sub(r"\s+", " ", part).strip() for part in SENTENCE_SPLIT.split(block.text)]
    result: list[str] = []
    for fragment in fragments:
        if not fragment:
            continue
        if len(fragment) > MAX_FRAGMENT:
            result.extend(part.strip() for part in re.split(r"[，,]", fragment) if part.strip())
        else:
            result.append(fragment)
    return result


def rule_hit_block_ids(blocks: list[Block]) -> set[str]:
    return {block.block_id for block in blocks if block.text and block.kind not in {"header_footer", "image_only_page"} and has_trigger(block.text)}


def extract_rule_candidates(blocks: list[Block]) -> list[dict]:
    candidates: list[dict] = []
    seen: set[str] = set()
    for block in blocks:
        if not block.text or block.kind in {"header_footer", "image_only_page"}:
            continue
        for fragment in split_fragments(block):
            if _too_short(fragment) or not has_trigger(fragment):
                continue
            key = re.sub(r"\s+", "", fragment).casefold()
            if key in seen:
                continue
            seen.add(key)
            candidates.append({
                "source": "rules",
                "block_ids": [block.block_id],
                "page": block.page,
                "quote": fragment,
                "requirement_text": fragment,
                "mandatory": is_mandatory(fragment),
                "modality": modality_evidence(fragment),
                **classify_by_keywords(fragment),
                "confidence": None,
                "extraction_method": f"规则候选 {RULES_VERSION} · 待人工确认",
            })
    return candidates
