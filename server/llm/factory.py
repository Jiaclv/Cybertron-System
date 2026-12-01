from __future__ import annotations

import os

from .base import LLMError, LLMProvider
from .openai_compatible import OpenAICompatibleLLM

_KEYS = ("CYBERTRON_LLM_BASE_URL", "CYBERTRON_LLM_MODEL", "CYBERTRON_LLM_API_KEY", "CYBERTRON_LLM_TIMEOUT", "CYBERTRON_LLM_MAX_TOKENS", "CYBERTRON_LLM_JSON_MODE", "CYBERTRON_LLM_RETRIES")
_provider: LLMProvider | None = None
_signature: tuple[str, ...] | None = None


def get_llm() -> LLMProvider | None:
    """没有配置模型时返回 None；调用方必须据此退回规则通道，不得伪装成 LLM 结果。"""
    global _provider, _signature
    current = tuple(os.getenv(key, "") for key in _KEYS)
    if _signature == current:
        return _provider
    _signature = current
    if not current[0] or not current[1]:
        _provider = None
        return None
    _provider = OpenAICompatibleLLM()
    return _provider


def llm_status() -> dict:
    try:
        llm = get_llm()
    except LLMError as exc:
        return {"configured": False, "provider": None, "model": None, "error": str(exc)}
    if llm is None:
        return {"configured": False, "provider": None, "model": None, "note": "未配置 LLM：需求抽取只使用规则通道，隐含义务和表格参数可能漏抽。"}
    return {
        **llm.describe(),
        "configured": True,
        "note": "LLM 已配置；所有输出都会经过校验门，未通过的建议不会进入评审界面。",
    }
