from __future__ import annotations

import math
import os

import httpx

from ..sanitize import display_url
from .base import EmbeddingProvider


class OpenAICompatibleEmbedding(EmbeddingProvider):
    provider = "openai_compatible"
    degraded = False

    def __init__(self) -> None:
        self.base_url = os.getenv("CYBERTRON_EMBEDDING_BASE_URL", "").rstrip("/")
        self.model = os.getenv("CYBERTRON_EMBEDDING_MODEL", "")
        self.api_key = os.getenv("CYBERTRON_EMBEDDING_API_KEY", "")
        self.dimension = int(os.getenv("CYBERTRON_EMBEDDING_DIM", "1024"))
        self.timeout = float(os.getenv("CYBERTRON_EMBEDDING_TIMEOUT", "30"))
        if not self.base_url or not self.model:
            raise ValueError("请先配置 CYBERTRON_EMBEDDING_BASE_URL 和 CYBERTRON_EMBEDDING_MODEL")

    def embed(self, texts: list[str]) -> list[list[float]]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        response = httpx.post(
            f"{self.base_url}/embeddings",
            headers=headers,
            json={"model": self.model, "input": texts, "encoding_format": "float"},
            timeout=self.timeout,
        )
        if response.status_code >= 400:
            # 不往外抛 httpx 的原始异常：它的消息里带着完整地址，而地址里可能写着查询串凭据。
            raise httpx.HTTPError(f"Embedding 服务返回 {response.status_code}")
        payload = response.json()
        data = sorted(payload["data"], key=lambda item: item["index"])
        vectors = [[float(value) for value in item["embedding"]] for item in data]
        if len(vectors) != len(texts) or any(len(v) != self.dimension for v in vectors):
            raise ValueError("Embedding API 返回数量或维度与配置不一致")
        normalized = []
        for vector in vectors:
            norm = math.sqrt(sum(value * value for value in vector))
            if not norm:
                raise ValueError("Embedding API 返回了零向量")
            normalized.append([value / norm for value in vector])
        return normalized

    def describe(self) -> dict:
        return {
            **super().describe(),
            "base_url": display_url(self.base_url),
            "api_key_configured": bool(self.api_key),
        }
