from __future__ import annotations

import os
from pathlib import Path

from .base import EmbeddingProvider
from .local import LocalHashEmbedding
from .openai_compatible import OpenAICompatibleEmbedding

ROOT = Path(__file__).resolve().parents[2]
_provider: EmbeddingProvider | None = None
_signature: tuple[str, ...] | None = None


def load_env_file() -> None:
    path = ROOT / ".env"
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def get_provider() -> EmbeddingProvider:
    global _provider, _signature
    keys = (
        "CYBERTRON_EMBEDDING_PROVIDER", "CYBERTRON_EMBEDDING_MODEL",
        "CYBERTRON_EMBEDDING_BASE_URL", "CYBERTRON_EMBEDDING_API_KEY",
        "CYBERTRON_EMBEDDING_DIM", "CYBERTRON_EMBEDDING_TIMEOUT",
    )
    current = tuple(os.getenv(key, "") for key in keys)
    if _provider is not None and _signature == current:
        return _provider
    kind = os.getenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    if kind == "local":
        _provider = LocalHashEmbedding(int(os.getenv("CYBERTRON_EMBEDDING_DIM", "256")))
    elif kind == "openai_compatible":
        _provider = OpenAICompatibleEmbedding()
    else:
        raise ValueError(f"不支持的 Embedding provider: {kind}")
    _signature = current
    return _provider
