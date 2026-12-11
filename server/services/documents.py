"""文档入库：解析成 DocumentModel → 保存页面与块 → 创建分析任务（由工作线程或调用方驱动抽取，不在入库请求里做）。"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path

from ..db import connect, database_path, now, transaction
from ..embeddings import get_provider
from ..jobs import create_job, get_job, run_job
from .document_model import DocumentModel, parse_document
from .extraction_runs import MODES, _search_text

__all__ = ["default_mode", "ingest_document", "seed_database", "reindex_all"]


def default_mode() -> str:
    mode = os.getenv("CYBERTRON_EXTRACT_MODE", "hybrid")
    return mode if mode in MODES else "hybrid"


def _store_blocks(conn, document_id: str, model: DocumentModel) -> None:
    conn.executemany(
        "INSERT INTO document_blocks(id, document_id, page, page_estimated, idx, kind, level, text, bbox, table_json, needs_ocr, parser_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        [(block.block_id, document_id, block.page, int(block.page_estimated), block.index, block.kind, block.level, block.text, json.dumps(block.bbox) if block.bbox else None, json.dumps(block.table, ensure_ascii=False) if block.table else None, int(block.needs_ocr), model.parser_version) for block in model.blocks],
    )


def _discard(document_id: str, stored_path: Path) -> None:
    with transaction() as conn:
        conn.execute("DELETE FROM requirements_fts WHERE requirement_id IN (SELECT id FROM requirements WHERE document_id = ?)", (document_id,))
        conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
    stored_path.unlink(missing_ok=True)


def ingest_document(filename: str, payload: bytes, model: DocumentModel, mode: str = "", llm=None) -> dict:
    digest = hashlib.sha256(payload).hexdigest()
    with connect() as conn:
        duplicate = conn.execute("SELECT id, name FROM documents WHERE sha256 = ?", (digest,)).fetchone()
    if duplicate:
        raise ValueError(f"文件内容已存在：{duplicate['name']}，未重复入库")
    document_id = str(uuid.uuid4())
    stored_path = database_path().parent / "uploads" / f"{document_id}{Path(filename).suffix.lower()}"
    stored_path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = now()
    ocr_pages = sum(1 for page in model.pages if page.needs_ocr)
    with transaction() as conn:
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model, parser_version, block_count, ocr_page_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (document_id, Path(filename).name, Path(filename).suffix.lower(), len(payload), digest, "ready", model.page_count, 0, timestamp, json.dumps(model.viewer_pages(), ensure_ascii=False), str(stored_path), "", model.parser_version, len(model.blocks), ocr_pages),
        )
        _store_blocks(conn, document_id, model)
    try:
        stored_path.write_bytes(payload)
        job, _ = create_job(document_id, mode or default_mode(), llm=llm)
    except Exception:
        _discard(document_id, stored_path)
        raise
    with connect() as conn:
        conn.execute("UPDATE documents SET embedding_model = ? WHERE id = ?", (get_provider().model, document_id))
    return {"id": document_id, "name": Path(filename).name, "page_count": model.page_count, "block_count": len(model.blocks), "parser": model.summary(), "job": job}


def seed_database() -> None:
    """空库启动时放入内置样例：每份以 rules 建任务并同步跑完，保证启动后首页就有数据。跑不完服务不启动。"""
    from .sample_data import SAMPLE_DOCUMENTS

    with connect() as conn:
        if conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]:
            return
    for filename, text in SAMPLE_DOCUMENTS:
        payload = text.encode("utf-8")
        model = parse_document(filename, payload, hashlib.sha256(payload).hexdigest())
        job_id = ingest_document(filename, payload, model, "rules", None)["job"]["id"]
        run_job(job_id)
        job = get_job(job_id)
        if job is None or job["status"] != "needs_review":
            state = "任务不存在" if job is None else f"{job['status']}：{job['error']}"
            raise RuntimeError(f"内置样例《{filename}》的规则抽取没有完成（{state}），服务不启动")


def reindex_all() -> dict:
    """Atomically replace vectors of requirements and evidence items with the active provider; business records stay untouched.

    清单在事务外读、向量在事务外算，最后才在一个事务里替换。替换只删两类旧行：这次读到的那些条目的，以及不属于当前提供者的
    （换了提供者或维度之后它们再也查不到）。读清单之后才入库的需求、才录入的证据不在清单里，它们的向量本来就是按当前提供者写的，
    保留不动——整表删除会把它们清掉，之后向量检索查不到，也没有任何提示。
    """
    import struct

    from ..embeddings import get_provider
    from .evidence import evidence_search_text

    provider = get_provider()
    with connect() as conn:
        rows = conn.execute("SELECT id, original_text, normalized_text FROM requirements ORDER BY rowid").fetchall()
        # 未撤销的证据条目也在这个提供者下重建：向量查询按提供者、模型和维度过滤，切换之后它们的旧向量再也查不到。
        items = conn.execute("SELECT id, title, content FROM evidence_items WHERE revoked_at IS NULL ORDER BY rowid").fetchall()

    def embed_all(texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), 64):
            vectors.extend(provider.embed(texts[start:start + 64]))
        return vectors

    vectors = embed_all([_search_text({"quote": row["original_text"], "requirement_text": row["normalized_text"]}) for row in rows])
    item_vectors = embed_all([evidence_search_text(row) for row in items])
    current = (provider.provider, provider.model, provider.dimension)
    with transaction() as conn:
        for table, column, ids in (("embeddings", "requirement_id", [row["id"] for row in rows]), ("evidence_embeddings", "evidence_id", [row["id"] for row in items])):
            conn.execute(f"DELETE FROM {table} WHERE {column} IN (SELECT value FROM json_each(?)) OR NOT (provider = ? AND model = ? AND dimension = ?)", (json.dumps(ids), *current))
        for row, vector in zip(rows, vectors):
            conn.execute(
                "INSERT INTO embeddings(requirement_id, provider, model, dimension, vector) VALUES(?,?,?,?,?)",
                (row["id"], *current, struct.pack(f"{len(vector)}f", *vector)),
            )
        for row, vector in zip(items, item_vectors):
            conn.execute(
                "INSERT INTO evidence_embeddings(evidence_id, provider, model, dimension, vector) VALUES(?,?,?,?,?)",
                (row["id"], *current, struct.pack(f"{len(vector)}f", *vector)),
            )
        conn.execute("UPDATE documents SET embedding_model = ?", (provider.model,))
        summary = f"{provider.model} · {len(rows)} 条需求" + (f" · {len(items)} 条证据" if items else "")
        conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(NULL,'embedding_reindexed',?,?)", (summary, now()))
    return {"count": len(rows), "evidence_count": len(items), **provider.describe()}
