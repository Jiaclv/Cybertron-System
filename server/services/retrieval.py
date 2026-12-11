from __future__ import annotations

import re
import sqlite3
import struct
from typing import Sequence

from ..db import REQUIREMENT_SELECT, requirement_from_row
from ..embeddings import get_provider

RRF_K = 60
# 每一路取回的条数上限。
PATH_LIMIT = 50


def tokenize(text: str) -> list[str]:
    lowered = text.lower()
    words = re.findall(r"[a-z0-9_.-]+", lowered)
    chinese = re.findall(r"[\u3400-\u9fff]", lowered)
    bigrams = ["".join(chinese[i:i + 2]) for i in range(len(chinese) - 1)]
    singles = chinese if len(chinese) == 1 else []
    return words + bigrams + singles


def fts_content(text: str) -> str:
    return " ".join(tokenize(text))


def _vector(blob: bytes) -> list[float]:
    return list(struct.unpack(f"{len(blob) // 4}f", blob))


def query_expression(query: str) -> str | None:
    """关键词路的匹配式：查询的前 30 个记号用 OR 连接。没有记号（查不出任何东西）时返回 None，这一路不检索。"""
    terms = tokenize(query)
    return " OR ".join(f'"{term}"' for term in terms[:30]) if terms else None


def bm25_ranking(conn: sqlite3.Connection, fts_table: str, id_column: str, expression: str, where: str = "", params: Sequence = (), limit: int = PATH_LIMIT) -> list[tuple[str, float]]:
    """关键词路：FTS5 表按 bm25 升序（越靠前越相关），返回 [(id, bm25 分数)]。

    where 追加在 MATCH 之后，用来只取某个范围的行（例如只取已批准的需求）；params 是它带的参数。
    表名、列名和 where 只接受代码里写的常量，来自请求的值一律走参数。
    """
    clause = f" AND {where}" if where else ""
    rows = conn.execute(
        f"SELECT {id_column}, bm25({fts_table}) AS rank_score FROM {fts_table} WHERE {fts_table} MATCH ?{clause} ORDER BY rank_score LIMIT ?",
        (expression, *params, limit),
    ).fetchall()
    return [(row[id_column], float(row["rank_score"])) for row in rows]


def vector_ranking(
    conn: sqlite3.Connection,
    table: str,
    id_column: str,
    provider,
    query: str,
    *,
    where: str = "",
    params: Sequence = (),
    limit: int = PATH_LIMIT,
    query_vector: list[float] | None = None,
) -> list[tuple[str, float]]:
    """向量路：取当前 provider / model / dimension 的向量算余弦，稳定降序，返回 [(id, 余弦)]。

    这个提供者一条向量都没有时不调用 Embedding，直接返回空列表。query_vector 给了就不再计算：同一个查询要查多张向量表时只算一次。
    """
    clause = f" AND {where}" if where else ""
    rows = conn.execute(
        f"SELECT {id_column}, vector FROM {table} WHERE provider = ? AND model = ? AND dimension = ?{clause}",
        (provider.provider, provider.model, provider.dimension, *params),
    ).fetchall()
    if not rows:
        return []
    if query_vector is None:
        query_vector = provider.embed([query])[0]
    scored = [(row[id_column], sum(a * b for a, b in zip(query_vector, _vector(row["vector"])))) for row in rows]
    return sorted(scored, key=lambda item: item[1], reverse=True)[:limit]


def has_vectors(conn: sqlite3.Connection, table: str, provider, *, where: str = "", params: Sequence = ()) -> bool:
    """当前提供者在这张向量表里、满足 where 的向量存不存在。用来决定要不要为一次查询算查询向量（多张表共用一次判断）。"""
    clause = f" AND {where}" if where else ""
    return conn.execute(
        f"SELECT 1 FROM {table} WHERE provider = ? AND model = ? AND dimension = ?{clause} LIMIT 1",
        (provider.provider, provider.model, provider.dimension, *params),
    ).fetchone() is not None


def rrf_fuse(lexical_ids: Sequence[str], semantic_ids: Sequence[str]) -> list[tuple[str, float, int | None, int | None]]:
    """两路名次用 RRF 融合：分数是各路 1 / (RRF_K + 名次) 之和。返回 (id, 分数, 关键词名次, 向量名次)，分数降序，同分按首次出现的顺序。"""
    lexical_ranks = {rid: index + 1 for index, rid in enumerate(lexical_ids)}
    semantic_ranks = {rid: index + 1 for index, rid in enumerate(semantic_ids)}
    fused = []
    for rid in dict.fromkeys([*lexical_ids, *semantic_ids]):
        lr = lexical_ranks.get(rid)
        sr = semantic_ranks.get(rid)
        score = (1 / (RRF_K + lr) if lr else 0) + (1 / (RRF_K + sr) if sr else 0)
        fused.append((rid, score, lr, sr))
    fused.sort(key=lambda item: item[1], reverse=True)
    return fused


def _hydrate(conn: sqlite3.Connection, ranked: list[tuple[str, float, int | None, int | None]], mode: str) -> list[dict]:
    results = []
    for requirement_id, score, lexical_rank, semantic_rank in ranked:
        row = conn.execute(REQUIREMENT_SELECT + " WHERE r.id = ?", (requirement_id,)).fetchone()
        if row:
            results.append({
                "requirement": requirement_from_row(row),
                "score": round(score, 6),
                "lexical_rank": lexical_rank,
                "semantic_rank": semantic_rank,
                "match_mode": mode,
            })
    return results


def search(conn: sqlite3.Connection, query: str, mode: str, limit: int) -> tuple[list[dict], str | None]:
    lexical: list[tuple[str, float]] = []
    semantic: list[tuple[str, float]] = []
    warning = None
    if mode in {"hybrid", "lexical"}:
        expression = query_expression(query)
        if expression:
            lexical = bm25_ranking(conn, "requirements_fts", "requirement_id", expression)
    if mode in {"hybrid", "semantic"}:
        provider = get_provider()
        semantic = vector_ranking(conn, "embeddings", "requirement_id", provider, query)
        if not semantic:
            warning = f"当前没有由 {provider.model} 建立的向量索引；请在新文档入库后检索。关键词检索不受影响。"
            if mode == "semantic":
                return [], warning
    if mode == "lexical":
        ranked = [(rid, 1.0 / (index + 1), index + 1, None) for index, (rid, _) in enumerate(lexical)]
        return _hydrate(conn, ranked[:limit], "关键词"), warning
    if mode == "semantic":
        ranked = [(rid, score, None, index + 1) for index, (rid, score) in enumerate(semantic)]
        return _hydrate(conn, ranked[:limit], "向量"), warning
    fused = rrf_fuse([rid for rid, _ in lexical], [rid for rid, _ in semantic])
    hydrated = _hydrate(conn, [(rid, score, lr, sr) for rid, score, lr, sr in fused[:limit]], "混合")
    for item, (_, _, lr, sr) in zip(hydrated, fused[:limit]):
        item["match_mode"] = "混合" if lr and sr else ("关键词" if lr else "向量")
    return hydrated, warning
