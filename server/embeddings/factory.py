from __future__ import annotations

import os
from pathlib import Path

from .base import EmbeddingProvider
from .local import LocalHashEmbedding
from .openai_compatible import OpenAICompatibleEmbedding

ROOT = Path(__file__).resolve().parents[2]
ENV_FILE_VARIABLE = "CYBERTRON_ENV_FILE"
_provider: EmbeddingProvider | None = None
_signature: tuple[str, ...] | None = None


def env_file() -> Path | None:
    """当前生效的配置文件，None 表示不加载任何配置。

    CYBERTRON_ENV_FILE 显式指定时只认这一个文件：指向不存在的文件或留空都不加载，也不会退回去读项目根目录的 .env。
    """
    override = os.environ.get(ENV_FILE_VARIABLE)
    if override is not None:
        override = override.strip()
        return Path(override) if override else None
    return ROOT / ".env"


def load_env_file() -> None:
    """把配置文件读进环境变量；已存在的环境变量优先，不会被文件里的值覆盖。"""
    path = env_file()
    try:
        # 用 is_file 而不是 exists：空路径和目录在 Windows 上都"存在"，读它们只会在启动时抛异常。
        if path is None or not path.is_file():
            return
    except OSError:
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
