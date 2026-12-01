from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "server" / "data" / "cybertron.db"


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
"""


def init_database() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


REQUIREMENT_SELECT = """
SELECT r.*, d.name AS document_name
FROM requirements r JOIN documents d ON d.id = r.document_id
"""


def requirement_from_row(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["mandatory"] = bool(item["mandatory"])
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
) -> list[dict]:
    clauses: list[str] = []
    params: list[str] = []
    if query:
        clauses.append("(r.original_text LIKE ? OR d.name LIKE ?)")
        params.extend([f"%{query}%", f"%{query}%"])
    if status:
        clauses.append("r.compliance_status = ?")
        params.append(status)
    if discipline:
        clauses.append("r.discipline = ?")
        params.append(discipline)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    rows = conn.execute(
        REQUIREMENT_SELECT + where + " ORDER BY r.mandatory DESC, r.updated_at DESC", params
    ).fetchall()
    return [requirement_from_row(row) for row in rows]
