from __future__ import annotations

from abc import ABC, abstractmethod


class EmbeddingProvider(ABC):
    """Replaceable embedding boundary; callers never depend on a vendor SDK."""

    provider: str
    model: str
    dimension: int
    degraded: bool = False

    @abstractmethod
    def embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError

    def describe(self) -> dict:
        return {
            "provider": self.provider,
            "model": self.model,
            "dimension": self.dimension,
            "degraded": self.degraded,
        }
