from __future__ import annotations

import os

from .base import LLMError, LLMProvider
from .openai_compatible import OpenAICompatibleLLM

# 决定适配器实例的全部环境变量：任何一项变了都要重新构造，llm_status() 才不会报出旧配置。
_KEYS = (
    "CYBERTRON_LLM_BASE_URL", "CYBERTRON_LLM_MODEL", "CYBERTRON_LLM_API_KEY", "CYBERTRON_LLM_TIMEOUT", "CYBERTRON_LLM_MAX_TOKENS",
    "CYBERTRON_LLM_JSON_MODE", "CYBERTRON_LLM_RETRIES", "CYBERTRON_LLM_TEMPERATURE", "CYBERTRON_LLM_REASONING_EFFORT",
)
_provider: LLMProvider | None = None
_signature: tuple[str | None, ...] | None = None


def get_llm() -> LLMProvider | None:
    """没有配置模型时返回 None；需要模型的操作必须据此明确失败，不得伪装成 LLM 结果，也不得悄悄退回规则通道。

    配置写错时抛 LLMError，而且每次调用都抛：出错的那份配置不写进缓存，后端不会在报过一次之后就把它当成"未配置"。
    """
    global _provider, _signature
    # 用 os.environ.get 而不是 os.getenv(key, "")：思考深度"未设置"（默认 max）和"设为空串"（请求里不带）是两种配置，缓存键必须分得开。
    current = tuple(os.environ.get(key) for key in _KEYS)
    if _signature == current:
        return _provider
    # 先构造、成功之后才记签名：构造抛异常时签名保持原样，下一次调用会重新构造并再次报错，而不是拿到 None。
    provider = None if not current[0] or not current[1] else OpenAICompatibleLLM()
    _provider, _signature = provider, current
    return provider


def llm_status() -> dict:
    try:
        llm = get_llm()
    except LLMError as exc:
        return {"configured": False, "provider": None, "model": None, "error": str(exc)}
    if llm is None:
        return {"configured": False, "provider": None, "model": None, "note": "未配置 LLM：需要模型的抽取不会运行，上传或发起分析时会明确提示；可以显式选择规则通道，但隐含义务和表格参数可能漏抽。"}
    return {
        **llm.describe(),
        "configured": True,
        "note": "LLM 已配置；所有输出都会经过校验门，未通过的建议不会进入评审界面。",
    }
