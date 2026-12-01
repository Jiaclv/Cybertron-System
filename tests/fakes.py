"""测试替身：按脚本返回结构化结果的假模型，用来验证校验门和编排，不进入生产代码。"""
from __future__ import annotations

import json
import re

from pydantic import BaseModel

from server.llm.base import LLMProvider, LLMResponse

BLOCK_PATTERN = re.compile(r"\[BLOCK (\S+) \| (\S+)\]\n(.*?)(?=\n\[BLOCK |\n\n【输出|\Z)", re.S)
CONTEXT_PATTERN = re.compile(r"【标题上下文】(.*?)\n\n【文档片段】", re.S)


def unit_blocks(user_message: str) -> dict[str, dict]:
    return {match.group(1): {"kind": match.group(2), "text": match.group(3).strip()} for match in BLOCK_PATTERN.finditer(user_message)}


def unit_context(user_message: str) -> str:
    match = CONTEXT_PATTERN.search(user_message)
    return match.group(1) if match else ""


def requirement(block_id: str, quote: str, text: str | None = None, **overrides) -> dict:
    item = {
        "block_ids": [block_id], "quote": quote, "requirement_text": text or quote, "mandatory": False, "modality": None,
        "category": "性能参数", "discipline": "电磁与损耗", "risk": "low", "risk_type": "无", "risk_reason": "", "confidence": 0.9,
    }
    item.update(overrides)
    return item


class FakeLLM(LLMProvider):
    """script(user_message) -> dict（UnitExtraction 内容）；抛 LLMError 模拟调用失败。"""

    provider = "fake"

    def __init__(self, script):
        self.script = script
        self.model = "fake-model"
        self.calls: list[str] = []

    def complete(self, messages, response_model: type[BaseModel] | None = None) -> LLMResponse:
        user = messages[-1]["content"]
        self.calls.append(user)
        result = self.script(user)
        if response_model is not None:
            parsed = response_model.model_validate(result)
        else:
            parsed = None
        return LLMResponse(content=json.dumps(result, ensure_ascii=False), parsed=parsed, model=self.model, prompt_tokens=120, completion_tokens=60, elapsed_ms=5)


def verdicts_for(user_message: str, verdict: str = "requirement") -> list[dict]:
    return [{"block_id": block_id, "verdict": verdict} for block_id in unit_blocks(user_message)]
