from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from pydantic import BaseModel


class LLMError(Exception):
    """模型调用失败：网络、服务端、输出被截断或无法解析为约定结构。"""


class LLMTransientError(LLMError):
    """可以重试的失败：超时、连接中断、限流和 5xx。"""


@dataclass
class LLMResponse:
    content: str
    parsed: BaseModel | None
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    elapsed_ms: int = 0


class LLMProvider(ABC):
    """可替换的模型边界：调用方只依赖结构化输出，不依赖某家 SDK。"""

    provider: str
    model: str

    @abstractmethod
    def complete(self, messages: list[dict], response_model: type[BaseModel] | None = None) -> LLMResponse:
        raise NotImplementedError

    def describe(self) -> dict:
        return {"provider": self.provider, "model": self.model}
