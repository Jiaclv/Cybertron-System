"""文档入库：解析成 DocumentModel → 保存页面与块 → 执行抽取运行。"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path

from ..db import connect, database_path, now, transaction
from ..embeddings import get_provider
from .document_model import DocumentModel, parse_document
from .extraction_runs import MODES, run_extraction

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
        run = run_extraction(model.blocks, document_id, mode or default_mode(), llm, model.parser_version)
    except Exception:
        _discard(document_id, stored_path)
        raise
    with connect() as conn:
        count = conn.execute("SELECT requirement_count FROM documents WHERE id = ?", (document_id,)).fetchone()[0]
        conn.execute("UPDATE documents SET embedding_model = ? WHERE id = ?", (get_provider().model, document_id))
    return {"id": document_id, "name": Path(filename).name, "requirement_count": count, "page_count": model.page_count, "block_count": len(model.blocks), "run": run, "parser": model.summary()}


def seed_database() -> None:
    from ..llm import get_llm
    from .sample_data import SAMPLE_DOCUMENTS

    with connect() as conn:
        if conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]:
            return
    for filename, text in SAMPLE_DOCUMENTS:
        payload = text.encode("utf-8")
        model = parse_document(filename, payload, hashlib.sha256(payload).hexdigest())
        ingest_document(filename, payload, model, "rules", None)


def reindex_all() -> dict:
    """Atomically replace vectors with the active provider; business records stay untouched."""
    import struct

    from ..embeddings import get_provider

    provider = get_provider()
    with connect() as conn:
        rows = conn.execute("SELECT id, original_text, normalized_text FROM requirements ORDER BY rowid").fetchall()
    texts = [row["original_text"] if row["original_text"] == row["normalized_text"] else f"{row['original_text']} {row['normalized_text']}" for row in rows]
    vectors: list[list[float]] = []
    for start in range(0, len(rows), 64):
        vectors.extend(provider.embed(texts[start:start + 64]))
    with transaction() as conn:
        conn.execute("DELETE FROM embeddings")
        for row, vector in zip(rows, vectors):
            conn.execute(
                "INSERT INTO embeddings(requirement_id, provider, model, dimension, vector) VALUES(?,?,?,?,?)",
                (row["id"], provider.provider, provider.model, provider.dimension, struct.pack(f"{len(vector)}f", *vector)),
            )
        conn.execute("UPDATE documents SET embedding_model = ?", (provider.model,))
        conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(NULL,'embedding_reindexed',?,?)", (f"{provider.model} · {len(rows)} 条需求", now()))
    return {"count": len(rows), **provider.describe()}
