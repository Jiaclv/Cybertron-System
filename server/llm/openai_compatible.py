from __future__ import annotations

import json
import os
import re
import time

import httpx
from pydantic import BaseModel, ValidationError

from ..sanitize import display_url, redact_secret
from .base import LLMError, LLMProvider, LLMResponse, LLMTransientError

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
REASONING_EFFORT_VARIABLE = "CYBERTRON_LLM_REASONING_EFFORT"
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def reasoning_effort_from_env() -> str | None:
    """思考深度：未设置时用 max；设为空字符串则请求里不带 reasoning_effort。

    写错的值直接报错，不悄悄换成别的档位：思考深度决定了耗时和用量，替换了就必须让人知道。
    """
    raw = os.environ.get(REASONING_EFFORT_VARIABLE)
    if raw is None:
        return REASONING_EFFORTS[-1]
    value = raw.strip()
    if not value:
        return None
    if value not in REASONING_EFFORTS:
        raise LLMError(f"{REASONING_EFFORT_VARIABLE} 取值无效：{value}（可选 {' / '.join(REASONING_EFFORTS)}；留空则请求里不带 reasoning_effort）")
    return value


def _number(variable: str, default: str, cast: type, minimum: float) -> float | int:
    """读取数值型配置。写错了抛 LLMError，由 llm_status() 原样报出来，而不是等到发请求时变成一个 500。"""
    raw = os.getenv(variable, default)
    try:
        value = cast(raw)
        if value < minimum:
            raise ValueError
        return value
    except ValueError:
        raise LLMError(f"{variable} 取值无效：{raw}（应为不小于 {minimum:g} 的数字）") from None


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
    """OpenAI 兼容的 /chat/completions：温度固定为 0，瞬时错误退避重试，格式错误给模型一次修正机会。

    只读取和返回 message.content。思考模型放在 message.reasoning_content 里的思考内容不保存、不返回，也不回喂给模型。
    服务端回来的错误消息和配置里的地址都可能带着凭据：对外报出之前一律遮蔽。
    """

    provider = "openai_compatible"

    def __init__(self) -> None:
        self.base_url = os.getenv("CYBERTRON_LLM_BASE_URL", "").rstrip("/")
        self.model = os.getenv("CYBERTRON_LLM_MODEL", "")
        self.api_key = os.getenv("CYBERTRON_LLM_API_KEY", "")
        self.timeout = _number("CYBERTRON_LLM_TIMEOUT", "120", float, 1)
        self.max_tokens = _number("CYBERTRON_LLM_MAX_TOKENS", "4096", int, 1)
        self.json_mode = os.getenv("CYBERTRON_LLM_JSON_MODE", "json_object")
        self.retries = _number("CYBERTRON_LLM_RETRIES", "2", int, 0)
        self.temperature = _number("CYBERTRON_LLM_TEMPERATURE", "0", float, 0)
        if not self.base_url or not self.model:
            raise LLMError("请先配置 CYBERTRON_LLM_BASE_URL 和 CYBERTRON_LLM_MODEL")
        self.reasoning_effort = reasoning_effort_from_env()
        # 预算和计数都按实际发出的 HTTP 请求算：重试和格式修正同样是真实调用。
        self.max_requests: int | None = None
        self.requests = 0

    def describe(self) -> dict:
        return {
            **super().describe(), "base_url": display_url(self.base_url), "api_key_configured": bool(self.api_key), "json_mode": self.json_mode,
            "max_tokens": self.max_tokens, "temperature": self.temperature, "reasoning_effort": self.reasoning_effort, "timeout": self.timeout,
        }

    def _post(self, messages: list[dict]) -> dict:
        if self.max_requests is not None and self.requests >= self.max_requests:
            raise LLMError(f"已达到调用上限（{self.max_requests} 次请求），未发送请求")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body: dict = {"model": self.model, "messages": messages, "temperature": self.temperature, "max_tokens": self.max_tokens}
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        if self.json_mode == "json_object":
            body["response_format"] = {"type": "json_object"}
        self.requests += 1
        try:
            response = httpx.post(f"{self.base_url}/chat/completions", headers=headers, json=body, timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise LLMTransientError(f"连接模型服务失败：{type(exc).__name__}") from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise LLMTransientError(f"模型服务返回 {response.status_code}")
        if response.status_code >= 400:
            # 有的服务会在错误消息里回显请求带的凭据：报出去之前先抹掉，密钥只能留在配置里。
            try:
                detail = response.json().get("error", {}).get("message", "")
            except ValueError:
                detail = response.text[:200]
            raise LLMError(f"模型服务拒绝请求（{response.status_code}）：{redact_secret(detail, self.api_key)}")
        try:
            return response.json()
        except ValueError as exc:
            raise LLMError("模型服务返回了非 JSON 响应") from exc

    @staticmethod
    def _content(payload: dict) -> str:
        """只取 message.content；同级的 reasoning_content 不读。"""
        try:
            choice = payload["choices"][0]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("模型响应缺少 choices") from exc
        if choice.get("finish_reason") == "length":
            raise LLMError("模型输出被截断：思考模型的思考内容也计入 CYBERTRON_LLM_MAX_TOKENS，请调大该值、调低 CYBERTRON_LLM_REASONING_EFFORT 或减小分块")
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
        # 这次调用里服务端已经报告过的用量。最后失败了也要带出去：失败的调用同样可能计费。
        spent_prompt = spent_completion = 0
        last_error: LLMError | None = None
        for attempt in range(self.retries + 1):
            try:
                payload = self._post(messages)
                prompt_tokens, completion_tokens = self._usage(payload)
                spent_prompt += prompt_tokens
                spent_completion += completion_tokens
                content = self._content(payload)
                parsed: BaseModel | None = None
                error: str | None = None
                if response_model is not None:
                    parsed, error = parse_structured(content, response_model)
                    if parsed is None:
                        last_error = LLMError(f"模型输出无法解析为约定结构：{error}")
                        # 回喂给模型的只有输出正文，不带思考内容。
                        repair = self._post(messages + [
                            {"role": "assistant", "content": content},
                            {"role": "user", "content": f"上面的输出不符合约定的 JSON 结构：{error}。请只返回修正后的 JSON，不要添加任何说明文字。"},
                        ])
                        extra_prompt, extra_completion = self._usage(repair)
                        spent_prompt += extra_prompt
                        spent_completion += extra_completion
                        prompt_tokens += extra_prompt
                        completion_tokens += extra_completion
                        content = self._content(repair)
                        parsed, error = parse_structured(content, response_model)
                if parsed is not None or response_model is None:
                    return LLMResponse(content=content, parsed=parsed, model=self.model, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, elapsed_ms=round((time.perf_counter() - started) * 1000))
                last_error = LLMError(f"模型输出无法解析为约定结构：{error}")
            except LLMTransientError as exc:
                last_error = exc
            except LLMError as exc:
                # 不可重试的失败（鉴权被拒、调用预算用尽等）：带上同一轮此前发生的原因，不让后一条盖住真正的错误。
                raise LLMError(f"{exc}；此前：{last_error}" if last_error is not None else str(exc), spent_prompt, spent_completion) from exc
            if attempt < self.retries:
                time.sleep(min(8, 1.5 * (2 ** attempt)))
        raise LLMError(f"模型调用失败（已重试 {self.retries} 次）：{last_error}", spent_prompt, spent_completion)
