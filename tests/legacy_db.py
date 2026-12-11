"""迁移测试用的两种旧结构数据库：旧库 A 是 MVP（提交 8d0196d）的 5 张表，旧库 B 是引入迁移之前的结构（9 张表、user_version = 0）。

建表语句、补列字典和 _ensure_columns 原样复制自当时的 server/db.py，之后不再跟着代码变。这里不从 server.db 导入任何东西：
否则"旧结构"会跟着现行代码一起变，迁移测试就测不到"旧库升级"这件事了。
"""
from __future__ import annotations

import json
import re
import sqlite3
import struct
from contextlib import closing
from pathlib import Path

DOCUMENT_ID = "legacy-doc-1"
REQUIREMENT_IDS = ("legacy-req-1", "legacy-req-2", "legacy-req-3")
TEXTS = ("质保期不得低于 24 个月。", "设备应支持远程告警。", "供应商必须提供中文测试报告。")
# compliance_status、workflow_state、owner、review_note、revision：人工评审留下的字段，迁移前后都必须原样保留。
REVIEWS = (
    ("met", "approved", "王工", "已确认质保期", 4),
    ("unknown", "pending", "", "", 1),
    ("unknown", "in_review", "李工", "", 2),
)

# 提交 8d0196d 的 server/db.py：documents、requirements 及两个索引、requirements_fts、embeddings、audit_events。
_MVP_SCHEMA = """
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

# 引入迁移之前 server/db.py 里 SCHEMA 的后半段：document_blocks、extraction_runs、block_verdicts、requirement_suggestions 及三个索引。
# 前半段与 _MVP_SCHEMA 逐字相同，所以两者拼起来就是改造前的完整 SCHEMA。
_LATER_SCHEMA = """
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
_PRE_MIGRATION_SCHEMA = _MVP_SCHEMA + _LATER_SCHEMA

# 旧库增量升级：CREATE TABLE IF NOT EXISTS 不会给已有表补列。
_DOCUMENT_COLUMNS = {
    "parser_version": "TEXT NOT NULL DEFAULT 'pypdf-v0'",
    "block_count": "INTEGER NOT NULL DEFAULT 0",
    "ocr_page_count": "INTEGER NOT NULL DEFAULT 0",
    "last_run_id": "TEXT",
}
_REQUIREMENT_COLUMNS = {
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


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row  # 上面的 _ensure_columns 用 row["name"] 读列名，连接不设 row_factory 会抛 TypeError
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _fts_content(text: str) -> str:
    """MVP 当时写进 requirements_fts 的检索文本（原样复制自 8d0196d 的 server/services/retrieval.py）。"""
    lowered = text.lower()
    words = re.findall(r"[a-z0-9_.-]+", lowered)
    chinese = re.findall(r"[\u3400-\u9fff]", lowered)
    bigrams = ["".join(chinese[i:i + 2]) for i in range(len(chinese) - 1)]
    singles = chinese if len(chinese) == 1 else []
    return " ".join(words + bigrams + singles)


def _seed_core(conn: sqlite3.Connection, stored_path: str) -> None:
    """只写 MVP 就有的列，其中一条需求带着人工评审结果：迁移必须原样保留这些数据。"""
    timestamp = "2026-12-01T00:00:00+00:00"
    conn.execute(
        "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (DOCUMENT_ID, "旧库技术规范.txt", ".txt", 128, "legacy-sha256-0001", "ready", 1, len(TEXTS), timestamp, json.dumps([{"page": 1, "text": "\n".join(TEXTS)}], ensure_ascii=False), stored_path, "local-hash-v1"),
    )
    for index, (requirement_id, text, review) in enumerate(zip(REQUIREMENT_IDS, TEXTS, REVIEWS, strict=True)):
        status, state, owner, note, revision = review
        conn.execute(
            "INSERT INTO requirements(id, document_id, source_locator, original_text, normalized_text, category, discipline, mandatory, risk, compliance_status, workflow_state, owner, review_note, revision, extraction_method, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (requirement_id, DOCUMENT_ID, f"第 1 页 · 块 {index}", text, text, "性能参数", "组件与附件", 1, "high", status, state, owner, note, revision, "规则候选 rules-v1", timestamp, timestamp),
        )
        conn.execute("INSERT INTO requirements_fts(requirement_id, content) VALUES(?,?)", (requirement_id, _fts_content(text)))
    conn.execute(
        "INSERT INTO embeddings(requirement_id, provider, model, dimension, vector) VALUES(?,?,?,?,?)",
        (REQUIREMENT_IDS[0], "local-hash-v1", "local-hash-v1", 4, struct.pack("<4f", 0.5, 0.5, 0.5, 0.5)),
    )
    conn.execute(
        "INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(?,'requirement_updated',?,?)",
        (REQUIREMENT_IDS[0], json.dumps({"compliance_status": "met", "workflow_state": "approved"}, ensure_ascii=False), timestamp),
    )


def _ids() -> dict:
    return {"document_id": DOCUMENT_ID, "requirement_ids": list(REQUIREMENT_IDS)}


def create_mvp_db(path: Path) -> dict:
    """旧库 A：MVP 的 5 张表，带数据；不写 user_version（保持 0）。"""
    path = Path(path)
    with closing(_connect(path)) as conn:
        conn.executescript(_MVP_SCHEMA)
        _seed_core(conn, str(path.parent / "uploads" / "legacy-doc-1.txt"))
        conn.commit()
    return _ids()


def create_pre_migration_db(path: Path) -> dict:
    """旧库 B：引入迁移之前的 9 张表加补列，带一次规则抽取的数据；user_version 保持 0。"""
    path = Path(path)
    timestamp = "2026-12-01T00:00:00+00:00"
    with closing(_connect(path)) as conn:
        conn.executescript(_PRE_MIGRATION_SCHEMA)
        _seed_core(conn, str(path.parent / "uploads" / "legacy-doc-1.txt"))
        _ensure_columns(conn, "documents", _DOCUMENT_COLUMNS)
        _ensure_columns(conn, "requirements", _REQUIREMENT_COLUMNS)
        conn.execute("UPDATE documents SET parser_version = ?, block_count = ?, ocr_page_count = 0, last_run_id = ? WHERE id = ?", ("docmodel-v1", len(TEXTS), "legacy-run-1", DOCUMENT_ID))
        for index, requirement_id in enumerate(REQUIREMENT_IDS):
            conn.execute("UPDATE requirements SET block_ids_json = ?, page = 1, source = 'rules', run_id = ?, needs_review = 0 WHERE id = ?", (json.dumps([f"legacy-block-{index + 1}"]), "legacy-run-1", requirement_id))
        conn.executemany(
            "INSERT INTO document_blocks(id, document_id, page, page_estimated, idx, kind, level, text, bbox, table_json, needs_ocr, parser_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            [(f"legacy-block-{index + 1}", DOCUMENT_ID, 1, 0, index, "paragraph", None, text, None, None, 0, "docmodel-v1") for index, text in enumerate(TEXTS)],
        )
        conn.execute(
            "INSERT INTO extraction_runs(id, document_id, mode, status, llm_configured, parser_version, stats_json, created_at) VALUES(?,?,?,?,?,?,?,?)",
            ("legacy-run-1", DOCUMENT_ID, "rules", "completed", 0, "docmodel-v1", "{}", timestamp),
        )
        conn.executemany("INSERT INTO block_verdicts(run_id, block_id, verdict) VALUES(?,?,?)", [("legacy-run-1", f"legacy-block-{index + 1}", "rule_hit") for index in range(len(TEXTS))])
        conn.execute(
            "INSERT INTO requirement_suggestions(id, run_id, document_id, source, block_ids_json, quote, requirement_text, mandatory, validation_status, requirement_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("legacy-suggestion-1", "legacy-run-1", DOCUMENT_ID, "rules", json.dumps(["legacy-block-1"]), TEXTS[0], TEXTS[0], 1, "accepted", REQUIREMENT_IDS[0], timestamp),
        )
        conn.commit()
    return _ids()
