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


def connect(path: Path | None = None) -> sqlite3.Connection:
    target = path if path is not None else database_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=15)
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


# 基线表结构，一条语句一个元素，由 1 号迁移逐条执行（迁移里不能用 executescript：它会先提交挂起的事务）。
# 这 14 条已经随 1 号迁移发布，之后不要再改：新增表或列在 server/migrations.py 的 MIGRATIONS 末尾追加迁移。
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS documents (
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
)""",
    """CREATE TABLE IF NOT EXISTS requirements (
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
)""",
    "CREATE INDEX IF NOT EXISTS idx_requirements_document ON requirements(document_id)",
    "CREATE INDEX IF NOT EXISTS idx_requirements_workflow ON requirements(workflow_state)",
    """CREATE VIRTUAL TABLE IF NOT EXISTS requirements_fts USING fts5(
    requirement_id UNINDEXED,
    content,
    tokenize='unicode61'
)""",
    """CREATE TABLE IF NOT EXISTS embeddings (
    requirement_id TEXT PRIMARY KEY REFERENCES requirements(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    dimension INTEGER NOT NULL,
    vector BLOB NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requirement_id TEXT,
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS document_blocks (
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
)""",
    "CREATE INDEX IF NOT EXISTS idx_blocks_document ON document_blocks(document_id, idx)",
    """CREATE TABLE IF NOT EXISTS extraction_runs (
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
)""",
    "CREATE INDEX IF NOT EXISTS idx_runs_document ON extraction_runs(document_id, created_at)",
    """CREATE TABLE IF NOT EXISTS block_verdicts (
    run_id TEXT NOT NULL REFERENCES extraction_runs(id) ON DELETE CASCADE,
    block_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    PRIMARY KEY (run_id, block_id)
)""",
    """CREATE TABLE IF NOT EXISTS requirement_suggestions (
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
)""",
    "CREATE INDEX IF NOT EXISTS idx_suggestions_document ON requirement_suggestions(document_id, validation_status)",
)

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


def init_database() -> dict:
    """把配置的数据库迁移到最新版本（迁移前自动备份）。失败时抛出 MigrationError，调用方不应继续启动。"""
    from .migrations import migrate  # migrations 要导入本模块的表结构，放在函数里避免循环导入

    return migrate()


REQUIREMENT_SELECT = """
SELECT r.*, d.name AS document_name
FROM requirements r JOIN documents d ON d.id = r.document_id
"""


def json_list(raw) -> list:
    """JSON 列读成列表。接口约定 parameters、standards 永远是数组：列里是空、字面的 null 或别的类型时都按空列表返回。"""
    value = json.loads(raw) if raw else []
    return value if isinstance(value, list) else []


def requirement_from_row(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["mandatory"] = bool(item["mandatory"])
    item["needs_review"] = bool(item.get("needs_review", 0))
    item["block_ids"] = json.loads(item.pop("block_ids_json", None) or "[]")
    item["parameters"] = json_list(item.pop("parameters_json", None))
    item["standards"] = json_list(item.pop("standards_json", None))
    item["human_edited"] = bool(item.get("human_edited", 0))  # uncertainty_reason 原样带出
    item.pop("approved_at", None)  # 批准时间只给证据检索用，不进需求对象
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
    item["parameters"] = json_list(item.pop("parameters_json", None))
    item["standards"] = json_list(item.pop("standards_json", None))
    item["mandatory"] = bool(item["mandatory"])
    item["needs_review"] = bool(item["needs_review"])  # decision、decided_at、uncertainty_reason 原样带出
    return item


# 建议行的目标决定由关联需求的工作流状态决定：待评审 ↔ pending，评审中 / 已批准 ↔ accepted，已驳回 ↔ rejected。
_DECISION_SQL = (
    "CASE (SELECT workflow_state FROM requirements WHERE requirements.id = requirement_suggestions.requirement_id) "
    "WHEN 'in_review' THEN 'accepted' WHEN 'approved' THEN 'accepted' WHEN 'rejected' THEN 'rejected' ELSE 'pending' END"
)


def sync_suggestion_decisions(conn: sqlite3.Connection, timestamp: str | None = None, *, requirement_id: str | None = None, run_id: str | None = None) -> int:
    """把建议行的 decision 对齐到关联需求的工作流状态，只改与目标决定不同的行（接受和驳回可以往返）。返回改动的行数。

    timestamp 是人工刚作出决定的时间：改成接受或驳回的行记上它，改回待定的行把它清空（历史在审计里）。
    重跑时按运行同步不带它：新建议行继承关联需求已有的决定，不另记时间。
    只有通过校验、挂着需求的建议行有决定；被校验门拒收的行保持待定。
    """
    where, params = ("requirement_id = ?", [requirement_id]) if requirement_id is not None else ("run_id = ?", [run_id])
    stamp = "" if timestamp is None else f", decided_at = CASE {_DECISION_SQL} WHEN 'pending' THEN NULL ELSE ? END"
    changed = conn.execute(
        f"UPDATE requirement_suggestions SET decision = {_DECISION_SQL}{stamp} "
        f"WHERE {where} AND requirement_id IS NOT NULL AND validation_status = 'accepted' AND decision <> {_DECISION_SQL}",
        ([timestamp] if timestamp is not None else []) + params,
    ).rowcount
    return changed


def list_suggestions(conn: sqlite3.Connection, document_id: str, status: str = "", limit: int = 500) -> list[dict]:
    clauses, params = ["document_id = ?"], [document_id]
    if status:
        clauses.append("validation_status = ?")
        params.append(status)
    rows = conn.execute(f"SELECT * FROM requirement_suggestions WHERE {' AND '.join(clauses)} ORDER BY rowid DESC LIMIT ?", params + [limit]).fetchall()
    return [suggestion_from_row(row) for row in rows]
