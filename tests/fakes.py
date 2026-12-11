"""测试替身：按脚本返回结构化结果的假模型，用来验证校验门和编排，不进入生产代码。"""
from __future__ import annotations

import json
import re
import threading
import time

from pydantic import BaseModel

from server.llm.base import LLMProvider, LLMResponse

BLOCK_PATTERN = re.compile(r"\[BLOCK (\S+) \| (\S+)\]\n(.*?)(?=\n\[BLOCK |\n\n【输出|\Z)", re.S)
CONTEXT_PATTERN = re.compile(r"【标题上下文】(.*?)\n\n【文档片段】", re.S)
# 符合性建议与证据重排的提示词：每条证据以单独一行【证据 n】开头，到下一行以【开头的行（下一条证据，或末尾的【输出】）为止。
EVIDENCE_BLOCK = re.compile(r"^【证据 (\d+)】\n(.*?)(?=^【|\Z)", re.S | re.M)
EVIDENCE_FIELD = re.compile(r"^(ID|是否适用|不适用原因)：(.*)$", re.M)
EVIDENCE_BODY = re.compile(r"^正文：(.*)", re.S | re.M)
# 假模型在四个标记下才做的事（标记写在证据的正文里）。这些 ID 都不在任何候选里。
FORGED_EVIDENCE_ID = "evidence:00000000-0000-0000-0000-000000000000"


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
    """script(user_message) -> dict（UnitExtraction 内容）；抛 LLMError 模拟调用失败。

    三个可选能力，默认都不启用、行为与原来相同：
    - delay：每次调用前先 sleep 这么多秒（并发时用来让调用彼此重叠）；
    - gate：给了就先等这个 threading.Event 置位，用来把模型卡在某一次调用上；
    - active / max_active：此刻正在进行的调用数和出现过的最大值，用锁维护。
    """

    provider = "fake"

    def __init__(self, script, delay: float = 0.0, gate: threading.Event | None = None):
        self.script = script
        self.model = "fake-model"
        self.calls: list[str] = []
        self.delay = delay
        self.gate = gate
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def complete(self, messages, response_model: type[BaseModel] | None = None) -> LLMResponse:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            user = messages[-1]["content"]
            self.calls.append(user)
            if self.gate is not None:
                self.gate.wait()
            if self.delay:
                time.sleep(self.delay)
            result = self.script(user)
            if response_model is not None:
                parsed = response_model.model_validate(result)
            else:
                parsed = None
            return LLMResponse(content=json.dumps(result, ensure_ascii=False), parsed=parsed, model=self.model, prompt_tokens=120, completion_tokens=60, elapsed_ms=5)
        finally:
            with self._lock:
                self.active -= 1


def verdicts_for(user_message: str, verdict: str = "requirement") -> list[dict]:
    return [{"block_id": block_id, "verdict": verdict} for block_id in unit_blocks(user_message)]


def evidence_blocks(user_message: str) -> list[dict]:
    """符合性建议或证据重排的提示词里的证据块：[{id, applicable, text}]，按提示词里的顺序。

    格式见 server/services/compliance.py 的 _evidence_block：ID、是否适用各占一行，正文在最后（可以有多行）。
    """
    blocks = []
    for match in EVIDENCE_BLOCK.finditer(user_message):
        fields = dict(EVIDENCE_FIELD.findall(match.group(2)))
        body = EVIDENCE_BODY.search(match.group(2))
        blocks.append({"id": fields.get("ID", "").strip(), "applicable": fields.get("是否适用", "").strip() == "适用", "text": (body.group(1) if body else "").strip()})
    return blocks


def fake_compliance(user_message: str) -> dict:
    """假模型的符合性建议：默认判 partial，引用前两条适用的证据。

    证据正文里有这些标记时（内置样例和测试数据里都没有，只有特意写进去才有）：
    - 含"（伪造证据）"→ 判 met，并引用一个不在候选里的证据 ID（门 C 应以 evidence_ref_unknown 拒收）；
    - 含"（无证据判符合）"→ 判 met，却不引用任何证据（门 C 应以 status_without_evidence 拒收）；
    - 含"（引用失效证据）"且有不适用的候选 → 引用第一条不适用的（门 C 应以 evidence_not_applicable 拒收）。
    """
    blocks = evidence_blocks(user_message)
    applicable = [block for block in blocks if block["applicable"]]
    text = "\n".join(block["text"] for block in blocks)
    if "（伪造证据）" in text:
        return {"status": "met", "evidence_ids": [FORGED_EVIDENCE_ID], "assumptions": [], "deviation": "", "clarifications": [], "reason_summary": "假模型：引用了不存在的证据"}
    if "（无证据判符合）" in text:
        return {"status": "met", "evidence_ids": [], "assumptions": [], "deviation": "", "clarifications": [], "reason_summary": "假模型：没有任何证据引用却判了符合"}
    if "（引用失效证据）" in text and any(not block["applicable"] for block in blocks):
        return {"status": "partial", "evidence_ids": [next(block["id"] for block in blocks if not block["applicable"])], "assumptions": [], "deviation": "", "clarifications": [], "reason_summary": "假模型：引用了不适用的证据"}
    return {
        "status": "partial", "evidence_ids": [block["id"] for block in applicable[:2]],
        "assumptions": ["假模型：假设产品资料适用于本项目"], "deviation": "假模型：偏差说明",
        "clarifications": ["假模型：请澄清适用型号"], "reason_summary": "假模型：理由摘要",
    }


def fake_rerank(user_message: str) -> dict:
    """假模型的证据重排：默认把候选倒序返回（所以看得出重排生效了），每条 applicable=true、reason 是一句固定说明。

    证据正文含"（伪造重排）"时，多返回一个不在候选里的 ID（重排校验应整份拒收，保留融合排序）。
    """
    blocks = evidence_blocks(user_message)
    items = [{"id": block["id"], "applicable": True, "reason": "假模型：与需求相关"} for block in reversed(blocks)]
    if any("（伪造重排）" in block["text"] for block in blocks):
        items.insert(0, {"id": FORGED_EVIDENCE_ID, "applicable": True, "reason": "假模型：不在候选里的证据"})
    return {"items": items}
