from __future__ import annotations

import hashlib
import math
import re

from .base import EmbeddingProvider


class LocalHashEmbedding(EmbeddingProvider):
    """Deterministic offline fallback, explicitly not a semantic production model."""

    provider = "local"
    degraded = True

    def __init__(self, dimension: int = 256):
        self.dimension = dimension
        self.model = "local-hash-v1"

    @staticmethod
    def _features(text: str) -> list[str]:
        text = text.lower()
        words = re.findall(r"[a-z0-9_.-]+", text)
        chinese = re.findall(r"[\u3400-\u9fff]", text)
        bigrams = ["".join(chinese[i:i + 2]) for i in range(len(chinese) - 1)]
        return words + chinese + bigrams

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            vector = [0.0] * self.dimension
            for feature in self._features(text):
                digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
                value = int.from_bytes(digest, "big")
                index = value % self.dimension
                sign = 1.0 if value & (1 << 63) else -1.0
                vector[index] += sign
            norm = math.sqrt(sum(value * value for value in vector))
            if norm:
                vector = [value / norm for value in vector]
            vectors.append(vector)
        return vectors
