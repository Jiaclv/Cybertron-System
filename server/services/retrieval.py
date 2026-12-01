from __future__ import annotations

import re
import sqlite3
import struct

from ..db import REQUIREMENT_SELECT, requirement_from_row
from ..embeddings import get_provider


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
        terms = tokenize(query)
        if terms:
            expression = " OR ".join(f'"{term}"' for term in terms[:30])
            rows = conn.execute(
                "SELECT requirement_id, bm25(requirements_fts) AS rank_score "
                "FROM requirements_fts WHERE requirements_fts MATCH ? ORDER BY rank_score LIMIT 50",
                (expression,),
            ).fetchall()
            lexical = [(row["requirement_id"], float(row["rank_score"])) for row in rows]
    if mode in {"hybrid", "semantic"}:
        provider = get_provider()
        rows = conn.execute(
            "SELECT requirement_id, vector FROM embeddings WHERE provider = ? AND model = ? AND dimension = ?",
            (provider.provider, provider.model, provider.dimension),
        ).fetchall()
        if rows:
            query_vector = provider.embed([query])[0]
            scored = []
            for row in rows:
                candidate = _vector(row["vector"])
                score = sum(a * b for a, b in zip(query_vector, candidate))
                scored.append((row["requirement_id"], score))
            semantic = sorted(scored, key=lambda item: item[1], reverse=True)[:50]
        else:
            warning = f"当前没有由 {provider.model} 建立的向量索引；请在新文档入库后检索。关键词检索不受影响。"
            if mode == "semantic":
                return [], warning
    if mode == "lexical":
        ranked = [(rid, 1.0 / (index + 1), index + 1, None) for index, (rid, _) in enumerate(lexical)]
        return _hydrate(conn, ranked[:limit], "关键词"), warning
    if mode == "semantic":
        ranked = [(rid, score, None, index + 1) for index, (rid, score) in enumerate(semantic)]
        return _hydrate(conn, ranked[:limit], "向量"), warning
    lexical_ranks = {rid: index + 1 for index, (rid, _) in enumerate(lexical)}
    semantic_ranks = {rid: index + 1 for index, (rid, _) in enumerate(semantic)}
    ids = set(lexical_ranks) | set(semantic_ranks)
    fused = []
    for rid in ids:
        lr = lexical_ranks.get(rid)
        sr = semantic_ranks.get(rid)
        score = (1 / (60 + lr) if lr else 0) + (1 / (60 + sr) if sr else 0)
        match_mode = "混合" if lr and sr else ("关键词" if lr else "向量")
        fused.append((rid, score, lr, sr, match_mode))
    fused.sort(key=lambda item: item[1], reverse=True)
    hydrated = _hydrate(conn, [(rid, score, lr, sr) for rid, score, lr, sr, _ in fused[:limit]], "混合")
    for item, source in zip(hydrated, fused[:limit]):
        item["match_mode"] = source[4]
    return hydrated, warning
