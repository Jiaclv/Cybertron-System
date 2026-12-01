from __future__ import annotations

import hashlib
import json
import struct
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..db import connect, database_path, transaction
from ..embeddings import get_provider
from .extraction import extract_requirements
from .retrieval import fts_content


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ingest_document(filename: str, payload: bytes, pages: list[dict]) -> dict:
    digest = hashlib.sha256(payload).hexdigest()
    with connect() as conn:
        duplicate = conn.execute("SELECT id, name FROM documents WHERE sha256 = ?", (digest,)).fetchone()
    if duplicate:
        raise ValueError(f"文件内容已存在：{duplicate['name']}，未重复入库")
    candidates = extract_requirements(pages)
    provider = get_provider()
    vectors = provider.embed([item["original_text"] for item in candidates]) if candidates else []
    document_id = str(uuid.uuid4())
    extension = Path(filename).suffix.lower()
    stored_path = database_path().parent / "uploads" / f"{document_id}{extension}"
    stored_path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = now()
    with transaction() as conn:
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (document_id, Path(filename).name, extension, len(payload), digest, "ready", len(pages), len(candidates), timestamp, json.dumps(pages, ensure_ascii=False), str(stored_path), provider.model),
        )
        for candidate, vector in zip(candidates, vectors):
            requirement_id = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO requirements(id, document_id, source_locator, original_text, normalized_text, category, discipline, mandatory, risk, compliance_status, workflow_state, owner, review_note, revision, extraction_method, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,'unknown','pending','','',1,?,?,?)",
                (requirement_id, document_id, candidate["source_locator"], candidate["original_text"], candidate["normalized_text"], candidate["category"], candidate["discipline"], int(candidate["mandatory"]), candidate["risk"], candidate["extraction_method"], timestamp, timestamp),
            )
            conn.execute("INSERT INTO requirements_fts(requirement_id, content) VALUES(?,?)", (requirement_id, fts_content(candidate["original_text"])))
            conn.execute(
                "INSERT INTO embeddings(requirement_id, provider, model, dimension, vector) VALUES(?,?,?,?,?)",
                (requirement_id, provider.provider, provider.model, provider.dimension, struct.pack(f"{len(vector)}f", *vector)),
            )
        conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(NULL,'document_ingested',?,?)", (f"{Path(filename).name} · {len(candidates)} 条需求候选", timestamp))
    try:
        stored_path.write_bytes(payload)
    except Exception:
        with transaction() as conn:
            conn.execute("DELETE FROM requirements_fts WHERE requirement_id IN (SELECT id FROM requirements WHERE document_id = ?)", (document_id,))
            conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
        raise
    return {"id": document_id, "name": Path(filename).name, "requirement_count": len(candidates), "page_count": len(pages)}


def seed_database() -> None:
    from .sample_data import SAMPLE_DOCUMENTS
    with connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    if count:
        return
    for filename, text in SAMPLE_DOCUMENTS:
        payload = text.encode("utf-8")
        pages = [{"page": index, "text": page} for index, page in enumerate(text.split("\f"), start=1)]
        ingest_document(filename, payload, pages)


def reindex_all() -> dict:
    """Atomically replace vectors with the active provider; business records stay untouched."""
    provider = get_provider()
    with connect() as conn:
        rows = conn.execute("SELECT id, original_text FROM requirements ORDER BY rowid").fetchall()
    vectors: list[list[float]] = []
    for start in range(0, len(rows), 64):
        vectors.extend(provider.embed([row["original_text"] for row in rows[start:start + 64]]))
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
