from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "server" / "data" / "cybertron.db"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def database_path() -> Path:
    return Path(os.getenv("CYBERTRON_DB_PATH", str(DEFAULT_DB)))


def connect() -> sqlite3.Connection:
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    extension TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    page_count INTEGER NOT NULL,
    requirement_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    content_json TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    embedding_model TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS requirements (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    source_locator TEXT NOT NULL,
    original_text TEXT NOT NULL,
    normalized_text TEXT NOT NULL,
    category TEXT NOT NULL,
    discipline TEXT NOT NULL,
    mandatory INTEGER NOT NULL,
    risk TEXT NOT NULL,
    compliance_status TEXT NOT NULL DEFAULT 'unknown',
    workflow_state TEXT NOT NULL DEFAULT 'pending',
    owner TEXT NOT NULL DEFAULT '',
    review_note TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    extraction_method TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_requirements_document ON requirements(document_id);
CREATE INDEX IF NOT EXISTS idx_requirements_workflow ON requirements(workflow_state);

CREATE VIRTUAL TABLE IF NOT EXISTS requirements_fts USING fts5(
    requirement_id UNINDEXED,
    content,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS embeddings (
    requirement_id TEXT PRIMARY KEY REFERENCES requirements(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    dimension INTEGER NOT NULL,
    vector BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requirement_id TEXT,
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS document_blocks (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page INTEGER,
    page_estimated INTEGER NOT NULL DEFAULT 0,
    idx INTEGER NOT NULL,
    kind TEXT NOT NULL,
    level INTEGER,
    text TEXT NOT NULL,
    bbox TEXT,
    table_json TEXT,
    needs_ocr INTEGER NOT NULL DEFAULT 0,
    parser_version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_blocks_document ON document_blocks(document_id, idx);

CREATE TABLE IF NOT EXISTS extraction_runs (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    llm_configured INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    prompt_version TEXT,
    parser_version TEXT,
    taxonomy_version TEXT,
    stats_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_document ON extraction_runs(document_id, created_at);

CREATE TABLE IF NOT EXISTS block_verdicts (
    run_id TEXT NOT NULL REFERENCES extraction_runs(id) ON DELETE CASCADE,
    block_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    PRIMARY KEY (run_id, block_id)
);

CREATE TABLE IF NOT EXISTS requirement_suggestions (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES extraction_runs(id) ON DELETE CASCADE,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    block_ids_json TEXT NOT NULL,
    quote TEXT NOT NULL,
    requirement_text TEXT NOT NULL,
    mandatory INTEGER NOT NULL,
    modality TEXT,
    category TEXT,
    discipline TEXT,
    risk TEXT,
    risk_type TEXT,
    risk_reason TEXT,
    confidence REAL,
    context TEXT,
    validation_status TEXT NOT NULL,
    validation_errors TEXT NOT NULL DEFAULT '[]',
    needs_review INTEGER NOT NULL DEFAULT 0,
    review_reason TEXT,
    requirement_id TEXT REFERENCES requirements(id) ON DELETE SET NULL,
    model TEXT,
    prompt_version TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_suggestions_document ON requirement_suggestions(document_id, validation_status);
"""

# 旧库增量升级：CREATE TABLE IF NOT EXISTS 不会给已有表补列。
DOCUMENT_COLUMNS = {
    "parser_version": "TEXT NOT NULL DEFAULT 'pypdf-v0'",
    "block_count": "INTEGER NOT NULL DEFAULT 0",
    "ocr_page_count": "INTEGER NOT NULL DEFAULT 0",
    "last_run_id": "TEXT",
}
REQUIREMENT_COLUMNS = {
    "block_ids_json": "TEXT NOT NULL DEFAULT '[]'",
    "page": "INTEGER",
    "source": "TEXT NOT NULL DEFAULT 'rules'",
    "suggestion_id": "TEXT",
    "run_id": "TEXT",
    "needs_review": "INTEGER NOT NULL DEFAULT 0",
    "review_reason": "TEXT",
    "modality": "TEXT",
    "risk_type": "TEXT",
    "risk_reason": "TEXT",
    "confidence": "REAL",
    "model": "TEXT",
    "prompt_version": "TEXT",
}


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def init_database() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        _ensure_columns(conn, "documents", DOCUMENT_COLUMNS)
        _ensure_columns(conn, "requirements", REQUIREMENT_COLUMNS)


REQUIREMENT_SELECT = """
SELECT r.*, d.name AS document_name
FROM requirements r JOIN documents d ON d.id = r.document_id
"""


def requirement_from_row(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["mandatory"] = bool(item["mandatory"])
    item["needs_review"] = bool(item.get("needs_review", 0))
    item["block_ids"] = json.loads(item.get("block_ids_json") or "[]")
    item.pop("block_ids_json", None)
    item.pop("created_at", None)
    item.pop("updated_at", None)
    return item


def get_requirement(conn: sqlite3.Connection, requirement_id: str) -> dict | None:
    row = conn.execute(REQUIREMENT_SELECT + " WHERE r.id = ?", (requirement_id,)).fetchone()
    return requirement_from_row(row) if row else None


def list_requirements(
    conn: sqlite3.Connection,
    query: str = "",
    status: str = "",
    discipline: str = "",
    needs_review: bool | None = None,
    source: str = "",
) -> list[dict]:
    clauses: list[str] = []
    params: list = []
    if query:
        clauses.append("(r.original_text LIKE ? OR r.normalized_text LIKE ? OR d.name LIKE ?)")
        params.extend([f"%{query}%", f"%{query}%", f"%{query}%"])
    if status:
        clauses.append("r.compliance_status = ?")
        params.append(status)
    if discipline:
        clauses.append("r.discipline = ?")
        params.append(discipline)
    if needs_review is not None:
        clauses.append("r.needs_review = ?")
        params.append(int(needs_review))
    if source:
        clauses.append("r.source = ?")
        params.append(source)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    rows = conn.execute(
        REQUIREMENT_SELECT + where + " ORDER BY r.needs_review DESC, r.mandatory DESC, r.updated_at DESC", params
    ).fetchall()
    return [requirement_from_row(row) for row in rows]


def block_from_row(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["page_estimated"] = bool(item["page_estimated"])
    item["needs_ocr"] = bool(item["needs_ocr"])
    item["bbox"] = tuple(json.loads(item["bbox"])) if item.get("bbox") else None
    item["table"] = json.loads(item["table_json"]) if item.get("table_json") else None
    item.pop("table_json", None)
    item["document_id"] = item.get("document_id")
    return item


def list_blocks(conn: sqlite3.Connection, document_id: str) -> list[dict]:
    rows = conn.execute("SELECT * FROM document_blocks WHERE document_id = ? ORDER BY idx", (document_id,)).fetchall()
    return [block_from_row(row) for row in rows]


def run_from_row(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["llm_configured"] = bool(item["llm_configured"])
    item["stats"] = json.loads(item.pop("stats_json") or "{}")
    return item


def list_runs(conn: sqlite3.Connection, document_id: str) -> list[dict]:
    rows = conn.execute("SELECT * FROM extraction_runs WHERE document_id = ? ORDER BY created_at DESC, rowid DESC", (document_id,)).fetchall()
    return [run_from_row(row) for row in rows]


def get_run(conn: sqlite3.Connection, run_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM extraction_runs WHERE id = ?", (run_id,)).fetchone()
    return run_from_row(row) if row else None


def suggestion_from_row(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["block_ids"] = json.loads(item.pop("block_ids_json") or "[]")
    item["validation_errors"] = json.loads(item.pop("validation_errors") or "[]")
    item["mandatory"] = bool(item["mandatory"])
    item["needs_review"] = bool(item["needs_review"])
    return item


def list_suggestions(conn: sqlite3.Connection, document_id: str, status: str = "", limit: int = 500) -> list[dict]:
    clauses, params = ["document_id = ?"], [document_id]
    if status:
        clauses.append("validation_status = ?")
        params.append(status)
    rows = conn.execute(f"SELECT * FROM requirement_suggestions WHERE {' AND '.join(clauses)} ORDER BY rowid DESC LIMIT ?", params + [limit]).fetchall()
    return [suggestion_from_row(row) for row in rows]
