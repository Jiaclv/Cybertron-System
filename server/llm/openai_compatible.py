from __future__ import annotations

import json
import os
import re
import time

import httpx
from pydantic import BaseModel, ValidationError

from .base import LLMError, LLMProvider, LLMResponse, LLMTransientError

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


def parse_structured(content: str, response_model: type[BaseModel]) -> tuple[BaseModel | None, str | None]:
    """容忍代码围栏和前后说明文字；解析失败时返回可以回喂给模型的错误说明。"""
    text = _FENCE.sub("", content.strip()).strip()
    candidates = [text]
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        candidates.insert(0, text[start:end + 1])
    errors: list[str] = []
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError as exc:
            errors.append(f"不是合法 JSON（{exc.msg}，位置 {exc.pos}）")
            continue
        try:
            return response_model.model_validate(data), None
        except ValidationError as exc:
            errors.append("; ".join(f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in exc.errors()[:5]))
    return None, " | ".join(errors)


class OpenAICompatibleLLM(LLMProvider):
    """OpenAI 兼容的 /chat/completions：温度固定为 0，瞬时错误退避重试，格式错误给模型一次修正机会。"""

    provider = "openai_compatible"

    def __init__(self) -> None:
        self.base_url = os.getenv("CYBERTRON_LLM_BASE_URL", "").rstrip("/")
        self.model = os.getenv("CYBERTRON_LLM_MODEL", "")
        self.api_key = os.getenv("CYBERTRON_LLM_API_KEY", "")
        self.timeout = float(os.getenv("CYBERTRON_LLM_TIMEOUT", "120"))
        self.max_tokens = int(os.getenv("CYBERTRON_LLM_MAX_TOKENS", "4096"))
        self.json_mode = os.getenv("CYBERTRON_LLM_JSON_MODE", "json_object")
        self.retries = int(os.getenv("CYBERTRON_LLM_RETRIES", "2"))
        self.temperature = float(os.getenv("CYBERTRON_LLM_TEMPERATURE", "0"))
        if not self.base_url or not self.model:
            raise LLMError("请先配置 CYBERTRON_LLM_BASE_URL 和 CYBERTRON_LLM_MODEL")

    def describe(self) -> dict:
        return {**super().describe(), "base_url": self.base_url, "api_key_configured": bool(self.api_key), "json_mode": self.json_mode, "max_tokens": self.max_tokens, "temperature": self.temperature}

    def _post(self, messages: list[dict]) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body: dict = {"model": self.model, "messages": messages, "temperature": self.temperature, "max_tokens": self.max_tokens}
        if self.json_mode == "json_object":
            body["response_format"] = {"type": "json_object"}
        try:
            response = httpx.post(f"{self.base_url}/chat/completions", headers=headers, json=body, timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise LLMTransientError(f"连接模型服务失败：{type(exc).__name__}") from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise LLMTransientError(f"模型服务返回 {response.status_code}")
        if response.status_code >= 400:
            try:
                detail = response.json().get("error", {}).get("message", "")
            except ValueError:
                detail = response.text[:200]
            raise LLMError(f"模型服务拒绝请求（{response.status_code}）：{detail}")
        try:
            return response.json()
        except ValueError as exc:
            raise LLMError("模型服务返回了非 JSON 响应") from exc

    @staticmethod
    def _content(payload: dict) -> str:
        try:
            choice = payload["choices"][0]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("模型响应缺少 choices") from exc
        if choice.get("finish_reason") == "length":
            raise LLMError("模型输出被截断：请调大 CYBERTRON_LLM_MAX_TOKENS 或减小分块")
        content = choice.get("message", {}).get("content")
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        if not isinstance(content, str) or not content.strip():
            raise LLMError("模型返回了空内容")
        return content

    @staticmethod
    def _usage(payload: dict) -> tuple[int, int]:
        usage = payload.get("usage") or {}
        return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)

    def complete(self, messages: list[dict], response_model: type[BaseModel] | None = None) -> LLMResponse:
        started = time.perf_counter()
        prompt_tokens = completion_tokens = 0
        last_error: Exception = LLMError("未执行调用")
        for attempt in range(self.retries + 1):
            try:
                payload = self._post(messages)
                prompt_tokens, completion_tokens = self._usage(payload)
                content = self._content(payload)
                parsed: BaseModel | None = None
                error: str | None = None
                if response_model is not None:
                    parsed, error = parse_structured(content, response_model)
                    if parsed is None:
                        repair = self._post(messages + [
                            {"role": "assistant", "content": content},
                            {"role": "user", "content": f"上面的输出不符合约定的 JSON 结构：{error}。请只返回修正后的 JSON，不要添加任何说明文字。"},
                        ])
                        extra_prompt, extra_completion = self._usage(repair)
                        prompt_tokens += extra_prompt
                        completion_tokens += extra_completion
                        content = self._content(repair)
                        parsed, error = parse_structured(content, response_model)
                if parsed is not None or response_model is None:
                    return LLMResponse(content=content, parsed=parsed, model=self.model, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, elapsed_ms=round((time.perf_counter() - started) * 1000))
                last_error = LLMError(f"模型输出无法解析为约定结构：{error}")
            except LLMTransientError as exc:
                last_error = exc
            if attempt < self.retries:
                time.sleep(min(8, 1.5 * (2 ** attempt)))
        raise LLMError(f"模型调用失败（已重试 {self.retries} 次）：{last_error}")
