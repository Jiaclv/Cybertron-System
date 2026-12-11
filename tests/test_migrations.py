"""数据库迁移与备份：全新库初始化、旧库升级、失败整体回滚、迁移前备份、保留份数与命令行。

用例只用 tmp_path 下的库，或显式传给 migrate(path) / status(path) / list_backups(path) 的路径；CYBERTRON_* 环境变量
一律在测试函数体内用 monkeypatch 设置（隔离夹具会先清掉它们，并把默认库指到临时目录）。
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server import jobs
import server.migrations as migrations_module
from legacy_db import REQUIREMENT_IDS, REVIEWS, TEXTS, create_mvp_db, create_pre_migration_db
from server.db import connect, init_database, list_requirements
from server.main import app
from server.migrations import MIGRATIONS, Migration, MigrationError, _apply_all, current_version, list_backups, main, migrate, status
from server.services.document_model import Block
from server.services.extraction_runs import run_extraction

ROOT = Path(__file__).resolve().parents[1]

# 版本号和迁移名都从清单推导：以后再追加迁移时，这里只需要关心真正变化的行为。
LATEST = MIGRATIONS[-1].version
ALL_APPLIED = [item.name for item in MIGRATIONS]
PENDING = [{"version": item.version, "name": item.name} for item in MIGRATIONS]
NEXT = LATEST + 1  # 各用例在清单末尾追加的假迁移
# 旧库 B 的 9 张表加 5 张 FTS5 影子表，共 14 张：迁移之前就有的表。
BASE_TABLES = ("documents", "requirements", "requirements_fts", "embeddings", "audit_events", "document_blocks", "extraction_runs", "block_verdicts", "requirement_suggestions")
SHADOW_TABLES = {"requirements_fts_config", "requirements_fts_content", "requirements_fts_data", "requirements_fts_docsize", "requirements_fts_idx"}
INDEXES = ("idx_requirements_document", "idx_requirements_workflow", "idx_blocks_document", "idx_runs_document", "idx_suggestions_document")
JOB_TABLES = ("analysis_jobs", "analysis_runs")
JOB_INDEXES = ("idx_jobs_document", "idx_jobs_queue", "idx_analysis_runs_job", "idx_extraction_runs_job")
# 4 号迁移（evidence_compliance）加的 4 张表与 1 个索引。evidence_fts 是 FTS5 虚拟表，自带 5 张影子表。
EVIDENCE_TABLES = ("evidence_items", "evidence_fts", "evidence_embeddings", "compliance_suggestions")
EVIDENCE_SHADOW_TABLES = {"evidence_fts_config", "evidence_fts_content", "evidence_fts_data", "evidence_fts_docsize", "evidence_fts_idx"}
EVIDENCE_INDEXES = ("idx_compliance_suggestions_requirement",)
FRESH = {"from_version": 0, "to_version": LATEST, "applied": ALL_APPLIED, "backup_path": None, "warnings": []}
UPTODATE = {"from_version": LATEST, "to_version": LATEST, "applied": [], "backup_path": None, "warnings": []}
# 人工评审留下的字段（compliance_status、workflow_state、owner、review_note、revision）：迁移、重跑都不能改动它们。
EXPECTED_REVIEWS = dict(zip(REQUIREMENT_IDS, REVIEWS, strict=True))


def review_fields(item: dict) -> tuple:
    return item["compliance_status"], item["workflow_state"], item["owner"], item["review_note"], item["revision"]


# 3 号迁移（candidate_fields）在两张候选表的行尾加的列的默认值。旧库 B 唯一的建议行挂在已批准的 legacy-req-1 上，所以它的 decision 回填成 accepted（decided_at 不另记时间）。
# requirements 的行尾再由 4 号迁移加一列 approved_at：不回填，旧行（包括已批准的旧行）都是 NULL。
CANDIDATE_TRAILING = {"requirements": ("[]", "[]", None, 0, None), "requirement_suggestions": ("[]", "[]", None, "accepted", None)}


def upgraded_rows(table: str, rows: list[tuple]) -> list[tuple]:
    """旧库 B 的某张表升级后的行：extraction_runs 的行末尾多一个 job_id（NULL），两张候选表的行末尾多出 3 号迁移的新列（requirements 再多 4 号迁移的 approved_at），其余表原样。"""
    trailing = (None,) if table == "extraction_runs" else CANDIDATE_TRAILING.get(table)
    return [(*row, *trailing) for row in rows] if trailing else rows


def use_database(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """让服务（以及不带路径的 db.connect()）用这个库，并固定用本地向量：与现有 API 夹具的配置一致。"""
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(path))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")


def backup_directory(path: Path) -> Path:
    return path.parent / "backups"


def directory_names(path: Path) -> list[str]:
    """backups 目录里全部文件的名字；目录不存在时为空列表。包括不属于备份的文件和残留的 -wal / -shm。"""
    directory = backup_directory(path)
    return sorted(item.name for item in directory.iterdir()) if directory.is_dir() else []


def place(path: Path, name: str, content: bytes = b"placeholder") -> Path:
    """在 backups 目录里放一个文件（预置的旧备份、必须不动的文件等），返回它的路径。"""
    target = backup_directory(path) / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return target


def version_of(path: Path) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return current_version(conn)


def dump_state(path):
    """结构、版本和每张表的全部行，用来比较迁移前、失败后、备份里三种状态。

    requirements_fts_config、requirements_fts_idx 是 FTS5 的 WITHOUT ROWID 影子表，没有 rowid，所以按全部列排序；全部表的数据照常比对。
    """
    with closing(sqlite3.connect(path)) as conn:
        state = {"user_version": current_version(conn), "schema": conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()}
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
            width = len(conn.execute(f"PRAGMA table_info({name})").fetchall())
            state[name] = conn.execute(f"SELECT * FROM {name} ORDER BY {', '.join(str(index) for index in range(1, width + 1))}").fetchall()
        return state


def broken(conn):
    conn.execute("CREATE TABLE half_done (id TEXT PRIMARY KEY)")
    conn.execute("ALTER TABLE requirements ADD COLUMN leftover TEXT")
    raise sqlite3.OperationalError("模拟迁移中途失败")


def uses_executescript(conn):
    conn.executescript("CREATE TABLE sneaky (id TEXT PRIMARY KEY);")


def never(conn):
    raise AssertionError("数据库已经是最新版本，这个迁移函数不应该被调用")


def nothing(conn):
    pass  # 清单不合法时 migrate 应当在打开数据库之前就失败，迁移函数不该被调用


def run_until_the_process_is_killed(path: Path, script: str) -> int:
    """在另一个进程里走真实的迁移路径，中途 os._exit() 把进程硬结束——没有任何清理的机会。返回它的退出码。"""
    done = subprocess.run([sys.executable, "-c", script, str(path)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.stderr == "", done.stderr  # 子进程不该因为别的原因出错
    return done.returncode


def kill_while_copying(path: Path) -> int:
    """备份只复制完第一批 5 页时进程被结束。Python 的 backup() 会一直循环到复制完，所以要在它的进度回调里结束进程。"""
    return run_until_the_process_is_killed(path, (
        "import os, sys\n"
        "import server.migrations as migrations\n"
        "def die_after_the_first_batch(status, remaining, total):\n"
        "    os._exit(1)\n"
        "def copy_then_die(source, target):\n"
        "    source.backup(target, pages=5, progress=die_after_the_first_batch)\n"
        "migrations._copy_pages = copy_then_die\n"
        "migrations.migrate(sys.argv[1])\n"
    ))


def kill_inside_the_migration(path: Path) -> int:
    """迁移事务里刚建了一张表时进程被结束。"""
    return run_until_the_process_is_killed(path, (
        "import os, sys\n"
        "import server.migrations as migrations\n"
        "def dies_midway(conn):\n"
        "    conn.execute('CREATE TABLE half_done (id TEXT PRIMARY KEY)')\n"
        "    os._exit(1)\n"
        "migrations.migrate(sys.argv[1], migrations.MIGRATIONS + (migrations.Migration(len(migrations.MIGRATIONS) + 1, 'dies', dies_midway),))\n"
    ))


def creates_table_then(statement):
    def apply(conn):
        conn.execute("CREATE TABLE half_done (id TEXT PRIMARY KEY)")
        conn.execute(statement)

    return apply


def test_fresh_database_is_initialised_without_backup(tmp_path):
    path = tmp_path / "data" / "fresh.db"
    assert migrate(path) == FRESH
    with closing(sqlite3.connect(path)) as conn:
        assert current_version(conn) == LATEST
        objects = {(row[0], row[1]) for row in conn.execute("SELECT type, name FROM sqlite_master")}
        documents = [row[1] for row in conn.execute("PRAGMA table_info(documents)")]
        requirements = [row[1] for row in conn.execute("PRAGMA table_info(requirements)")]
        suggestions = [row[1] for row in conn.execute("PRAGMA table_info(requirement_suggestions)")]
        assert {("table", name) for name in JOB_TABLES} <= objects and {("index", name) for name in JOB_INDEXES} <= objects
        assert suggestions[-5:] == ["parameters_json", "standards_json", "uncertainty_reason", "decision", "decided_at"]  # 3 号迁移加在建议表行尾的五列
        assert [row[1] for row in conn.execute("PRAGMA table_info(analysis_runs)")][-1] == "context_json"
        # 4 号迁移：证据与符合性建议的 4 张表（evidence_fts 连同 5 张影子表）、1 个索引；任务表的最后一列是任务输入
        assert {("table", name) for name in (*EVIDENCE_TABLES, *sorted(EVIDENCE_SHADOW_TABLES))} <= objects and {("index", name) for name in EVIDENCE_INDEXES} <= objects
        assert [row[1] for row in conn.execute("PRAGMA table_info(analysis_jobs)")][-1] == "input_json"
        assert conn.execute("SELECT COUNT(*) FROM evidence_items").fetchone()[0] == 0 and conn.execute("SELECT COUNT(*) FROM compliance_suggestions").fetchone()[0] == 0
    assert {("table", name) for name in BASE_TABLES} <= objects
    assert {("index", name) for name in INDEXES} <= objects
    assert documents[-4:] == ["parser_version", "block_count", "ocr_page_count", "last_run_id"]
    assert len(requirements) == 35 and requirements[-4:] == ["standards_json", "uncertainty_reason", "human_edited", "approved_at"]
    assert not backup_directory(path).exists()


def test_database_that_already_has_other_tables_is_backed_up_before_migrating(tmp_path):
    """全新库的判定是「库里没有任何用户表」：只要已经有表（哪怕没有 documents），就按旧库先备份再迁移，原有的表和数据不动。"""
    path = tmp_path / "other.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE unrelated (value TEXT)")
        conn.execute("INSERT INTO unrelated VALUES ('keep me')")
        conn.commit()
    before = dump_state(path)
    result = migrate(path)
    assert result["applied"] == ALL_APPLIED
    names = directory_names(path)
    assert names == [Path(result["backup_path"]).name] and names[0].endswith(".v0.db")
    assert dump_state(backup_directory(path) / names[0]) == before
    after = dump_state(path)
    assert after["user_version"] == LATEST and after["unrelated"] == before["unrelated"]
    assert {"documents", "requirements", "unrelated"} <= set(after)


def test_init_database_migrates_the_configured_database(tmp_path, monkeypatch):
    configured = tmp_path / "configured" / "configured.db"
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(configured))
    # 薄封装：不带路径的 init_database() 迁移的就是配置指向的库，结果与对全新库调用 migrate() 相同
    assert init_database() == migrate(tmp_path / "other" / "other.db") == FRESH
    assert version_of(configured) == LATEST
    assert not (tmp_path / "default.db").exists()  # 不是隔离夹具给的默认库
    assert not backup_directory(configured).exists()


def test_connect_uses_the_given_path_and_defaults_to_the_configured_database(tmp_path, monkeypatch):
    configured, explicit = tmp_path / "configured.db", tmp_path / "elsewhere" / "explicit.db"
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(configured))
    with closing(connect(explicit)) as conn:  # 显式路径：打开的是这个文件，不是配置指向的库
        conn.execute("CREATE TABLE probe (value TEXT)")
        conn.commit()
    with closing(connect()) as conn:  # 不带路径：仍然用 CYBERTRON_DB_PATH
        conn.execute("CREATE TABLE probe (value TEXT)")
        conn.commit()
    for path in (explicit, configured):
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert [row[1] for row in conn.execute("PRAGMA table_info(probe)")] == ["value"]


def test_dump_state_covers_every_table_including_fts_shadow_tables(tmp_path):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    state = dump_state(path)
    assert set(state) == {"user_version", "schema", *BASE_TABLES, *SHADOW_TABLES}
    for name in ("requirements", "requirements_fts", "requirements_fts_data", "requirements_fts_docsize", "requirements_fts_idx", "embeddings", "audit_events"):
        assert state[name], name


@pytest.mark.parametrize("create_legacy", [create_mvp_db, create_pre_migration_db], ids=["旧库 A（MVP）", "旧库 B（改造前）"])
def test_fresh_and_upgraded_databases_have_the_same_structure(tmp_path, create_legacy):
    fresh, legacy = tmp_path / "fresh.db", tmp_path / "legacy.db"
    create_legacy(legacy)
    assert migrate(fresh)["applied"] == migrate(legacy)["applied"] == ALL_APPLIED
    with closing(sqlite3.connect(fresh)) as first, closing(sqlite3.connect(legacy)) as second:
        objects = [(row[0], row[1]) for row in first.execute("SELECT type, name FROM sqlite_master ORDER BY type, name")]
        assert objects == [(row[0], row[1]) for row in second.execute("SELECT type, name FROM sqlite_master ORDER BY type, name")]
        assert {("table", name) for name in BASE_TABLES + JOB_TABLES + EVIDENCE_TABLES + tuple(sorted(EVIDENCE_SHADOW_TABLES))} <= set(objects)
        assert {("index", name) for name in INDEXES + JOB_INDEXES + EVIDENCE_INDEXES} <= set(objects)
        for table in BASE_TABLES + JOB_TABLES + EVIDENCE_TABLES:
            assert first.execute(f"PRAGMA table_info({table})").fetchall() == second.execute(f"PRAGMA table_info({table})").fetchall(), table
        assert current_version(first) == current_version(second) == LATEST
        for conn in (first, second):  # 两边都是迁移之后才建的表：任务表的最后一列是任务输入
            assert [row[1] for row in conn.execute("PRAGMA table_info(analysis_jobs)")][-1] == "input_json"


def test_mvp_database_is_upgraded_and_existing_data_stays_usable(tmp_path, monkeypatch):
    path = tmp_path / "mvp.db"
    create_mvp_db(path)
    result = migrate(path)
    backups = directory_names(path)
    assert (result["from_version"], result["to_version"], result["applied"], result["warnings"]) == (0, LATEST, ALL_APPLIED, [])
    assert backups == [Path(result["backup_path"]).name] and result["backup_path"].name.endswith(".v0.db")
    use_database(monkeypatch, path)
    with closing(connect()) as conn:
        items = {item["id"]: item for item in list_requirements(conn)}
        document = conn.execute("SELECT * FROM documents WHERE id = ?", ("legacy-doc-1",)).fetchone()
    assert set(items) == set(REQUIREMENT_IDS)
    for requirement_id, expected in EXPECTED_REVIEWS.items():
        assert review_fields(items[requirement_id]) == expected, requirement_id
        assert items[requirement_id]["source"] == "rules" and items[requirement_id]["needs_review"] is False and items[requirement_id]["block_ids"] == []
    assert document["parser_version"] == "pypdf-v0" and document["block_count"] == 0 and document["last_run_id"] is None
    with TestClient(app) as client:  # 此时已是最新版本：启动不再迁移，也不再产生备份
        listed = client.get("/api/requirements").json()["items"]
        assert len(listed) == 3 and {item["id"] for item in listed} == set(REQUIREMENT_IDS)
        detail = client.get("/api/requirements/legacy-req-1").json()
        assert review_fields(detail["requirement"]) == EXPECTED_REVIEWS["legacy-req-1"]
        assert [audit["action"] for audit in detail["audits"]] == ["requirement_updated"]
        assert client.post("/api/analysis/jobs", json={"document_id": "legacy-doc-1", "mode": "rules"}).status_code == 409  # 旧文档没有块：建任务被拒，现有行为
    assert directory_names(path) == backups
    run = run_extraction([Block("b1", 1, 1, "paragraph", "质保期不得低于 24 个月。卖方应提供备品备件清单。")], "legacy-doc-1", "rules", None, "docmodel-v1")
    assert run["status"] == "completed" and run["requirements_created"] == 1
    with closing(connect()) as conn:
        items = {item["original_text"]: item for item in list_requirements(conn)}
        document = conn.execute("SELECT * FROM documents WHERE id = ?", ("legacy-doc-1",)).fetchone()
    added = items.pop("卖方应提供备品备件清单。")
    assert added["source"] == "rules" and added["needs_review"] is False
    kept = items["质保期不得低于 24 个月。"]
    assert kept["id"] == "legacy-req-1" and review_fields(kept) == EXPECTED_REVIEWS["legacy-req-1"]  # 重新抽取没有改写旧需求
    assert document["last_run_id"] == run["run_id"] and document["parser_version"] == "pypdf-v0"


def test_pre_migration_database_is_upgraded_on_startup_and_existing_data_stays_usable(tmp_path, monkeypatch, caplog):
    path = tmp_path / "pre.db"
    create_pre_migration_db(path)
    use_database(monkeypatch, path)
    before = dump_state(path)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        with TestClient(app) as client:
            lines = [record.getMessage() for record in caplog.records if record.name == "uvicorn.error"]
            assert len(lines) == 1 and f"数据库已从版本 0 升级到 {LATEST}（{'、'.join(ALL_APPLIED)}）" in lines[0]
            assert Path(lines[0].split("迁移前备份：", 1)[1]) == backup_directory(path) / directory_names(path)[0]
            assert "旧库技术规范" not in lines[0] and "王工" not in lines[0]  # 启动日志只写版本和备份位置，不写任何文档内容
            after = dump_state(path)
            # 旧库 B 本来就有全部表和列：迁移补上任务相关的两张表、四个索引、extraction_runs 末尾的 job_id 列和 3 号迁移的新列，原有的值都不动。
            assert after["user_version"] == LATEST
            for table in (*BASE_TABLES, *SHADOW_TABLES):
                expected = upgraded_rows(table, before[table])
                assert after[table] == expected, table
            assert after["analysis_jobs"] == [] and after["analysis_runs"] == []
            with closing(sqlite3.connect(path)) as conn:
                assert [row[1] for row in conn.execute("PRAGMA table_info(extraction_runs)")][-1] == "job_id"
                objects = {(row[0], row[1]) for row in conn.execute("SELECT type, name FROM sqlite_master")}
            assert {("table", name) for name in JOB_TABLES} | {("index", name) for name in JOB_INDEXES} <= objects
            dashboard = client.get("/api/dashboard").json()
            assert dashboard["documents"] == 1
            assert dashboard["stats"]["total"] == 3 and dashboard["stats"]["approved"] == 1
            items = {item["id"]: item for item in client.get("/api/requirements").json()["items"]}
            assert {requirement_id: review_fields(item) for requirement_id, item in items.items()} == EXPECTED_REVIEWS
            created = client.post("/api/analysis/jobs", json={"document_id": "legacy-doc-1", "mode": "rules"})
            assert created.status_code == 201, created.text
            jobs.run_job(created.json()["id"])  # 工作线程数为 0（隔离夹具的默认值）：由测试同步驱动
            rerun = client.get(f"/api/analysis/jobs/{created.json()['id']}").json()
            assert rerun["status"] == "needs_review" and rerun["result"]["requirements_created"] == 0  # 三句都已存在，只新增运行记录
            assert len(client.get("/api/documents/legacy-doc-1/runs").json()["items"]) == 2
            patched = client.patch("/api/requirements/legacy-req-2", json={"compliance_status": "met", "workflow_state": "approved"})
            assert patched.status_code == 200 and patched.json()["requirement"]["revision"] == 2
            exported = client.get("/api/export/requirements.csv")
            assert exported.status_code == 200 and all(text in exported.content.decode("utf-8-sig") for text in TEXTS)


def test_version_1_database_is_upgraded_without_touching_its_existing_runs(tmp_path):
    """上一版程序留下的库（版本 1，里面有抽取运行）：执行它之后的全部迁移（analysis_jobs、candidate_fields、evidence_compliance），备份名带着迁移前的 v1，原有的行一行不变。"""
    path = tmp_path / "version1.db"
    create_pre_migration_db(path)
    assert migrate(path, MIGRATIONS[:1])["to_version"] == 1
    with closing(connect(path)) as conn:
        conn.execute(
            "INSERT INTO extraction_runs(id, document_id, mode, status, llm_configured, model, prompt_version, stats_json, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("earlier-run", "legacy-doc-1", "hybrid", "completed", 1, "older-model", "extract-v1", "{}", "2026-12-09T00:00:00+00:00"),
        )
        conn.commit()
    before = dump_state(path)
    assert before["user_version"] == 1 and len(before["extraction_runs"]) == 2
    result = migrate(path)
    assert (result["from_version"], result["to_version"], result["applied"], result["warnings"]) == (1, LATEST, ALL_APPLIED[1:], [])
    assert Path(result["backup_path"]).name.endswith(".v1.db") and version_of(result["backup_path"]) == 1  # 备份名只取决于迁移前的版本，与 LATEST 无关
    assert dump_state(Path(result["backup_path"])) == before  # 备份里是迁移前的版本 1
    after = dump_state(path)
    assert after["user_version"] == LATEST
    for table in (*BASE_TABLES, *SHADOW_TABLES):
        expected = upgraded_rows(table, before[table])
        assert after[table] == expected, table  # 每一行都不变；抽取运行的行只在末尾多一个 NULL（新的 job_id 列），两张候选表的行末尾多出 3 号迁移的新列
    assert after["analysis_jobs"] == [] and after["analysis_runs"] == []
    with closing(sqlite3.connect(path)) as conn:
        assert [row[1] for row in conn.execute("PRAGMA table_info(extraction_runs)")][-1] == "job_id"
        assert conn.execute("SELECT COUNT(*) FROM extraction_runs WHERE job_id IS NULL").fetchone()[0] == 2


def test_version_2_database_is_upgraded_and_suggestion_decisions_are_backfilled(tmp_path, monkeypatch):
    """版本 2 的库（任务功能之后的结构）升级到最新版本：从 candidate_fields 起逐个执行，备份名带着迁移前的 v2，原有的值都不动。

    建议行的决定按关联需求此刻的评审状态回填：评审中和已批准的是 accepted，已驳回的是 rejected，待评审的保持 pending；
    被校验门拒收的行（没有关联需求）不动；回填不另记时间，decided_at 都是空。
    """
    path = tmp_path / "version2.db"
    create_pre_migration_db(path)
    assert migrate(path, MIGRATIONS[:2])["to_version"] == 2
    timestamp = "2026-12-05T00:00:00+00:00"
    with closing(connect(path)) as conn:
        conn.execute(
            "INSERT INTO requirements(id, document_id, source_locator, original_text, normalized_text, category, discipline, mandatory, risk, compliance_status, workflow_state, owner, review_note, revision, extraction_method, created_at, updated_at, block_ids_json, source, run_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("legacy-req-4", "legacy-doc-1", "第 1 页 · 块 3", "已驳回的需求。", "已驳回的需求。", "其他", "总体与方案", 0, "low", "gap", "rejected", "王工", "不属于供货范围", 3, "规则候选 rules-v2", timestamp, timestamp, '["legacy-block-3"]', "rules", "legacy-run-1"),
        )
        conn.executemany(
            "INSERT INTO requirement_suggestions(id, run_id, document_id, source, block_ids_json, quote, requirement_text, mandatory, validation_status, requirement_id, validation_errors, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("s-pending", "legacy-run-1", "legacy-doc-1", "rules", '["legacy-block-2"]', TEXTS[1], TEXTS[1], 1, "accepted", "legacy-req-2", "[]", timestamp),
                ("s-in-review", "legacy-run-1", "legacy-doc-1", "rules", '["legacy-block-3"]', TEXTS[2], TEXTS[2], 1, "accepted", "legacy-req-3", "[]", timestamp),
                ("s-rejected", "legacy-run-1", "legacy-doc-1", "rules", '["legacy-block-3"]', "已驳回的需求。", "已驳回的需求。", 0, "accepted", "legacy-req-4", "[]", timestamp),
                ("s-gate-rejected", "legacy-run-1", "legacy-doc-1", "llm", '["legacy-block-2"]', "原文里没有的引文", "被校验门拒收的建议", 0, "rejected", None, '["quote_not_in_source"]', timestamp),
            ],
        )
        conn.commit()
    before = dump_state(path)
    assert before["user_version"] == 2 and len(before["requirement_suggestions"]) == 5
    result = migrate(path)
    assert (result["from_version"], result["to_version"], result["applied"], result["warnings"]) == (2, LATEST, ALL_APPLIED[2:], [])
    assert Path(result["backup_path"]).name.endswith(".v2.db") and version_of(result["backup_path"]) == 2  # 备份名只取决于迁移前的版本
    assert dump_state(Path(result["backup_path"])) == before  # 备份里是迁移前的版本 2
    after = dump_state(path)
    decisions = {"legacy-suggestion-1": "accepted", "s-pending": "pending", "s-in-review": "accepted", "s-rejected": "rejected", "s-gate-rejected": "pending"}
    for table in (*BASE_TABLES, *SHADOW_TABLES):
        if table == "requirements":
            assert after[table] == [(*row, "[]", "[]", None, 0, None) for row in before[table]], table  # 3 号迁移的新列都是默认值（人工改过的标记是 0），4 号迁移的批准时间是 NULL
        elif table == "requirement_suggestions":
            # 原有的值不变；参数、标准、不确定原因是默认值，决定按关联需求的评审状态回填，decided_at 都是空
            assert after[table] == [(*row, "[]", "[]", None, decisions[row[0]], None) for row in before[table]], table
        else:
            # 其余表原样。extraction_runs 的 job_id 列是 2 号迁移加的：从版本 2 升级时它已经在那里，行不变。
            assert after[table] == (before[table] if table == "extraction_runs" else upgraded_rows(table, before[table])), table
    with closing(sqlite3.connect(path)) as conn:
        assert [row[1] for row in conn.execute("PRAGMA table_info(analysis_runs)")][-1] == "context_json"
    use_database(monkeypatch, path)
    with TestClient(app) as client:  # 此时已是最新版本：启动不再迁移，也不再产生备份
        items = {item["id"]: item for item in client.get("/api/requirements").json()["items"]}
        assert set(items) == {*REQUIREMENT_IDS, "legacy-req-4"}
        for requirement_id, expected in EXPECTED_REVIEWS.items():
            assert review_fields(items[requirement_id]) == expected, requirement_id  # 人工评审留下的字段不变
        assert all((item["parameters"], item["standards"], item["uncertainty_reason"], item["human_edited"]) == ([], [], None, False) for item in items.values())
        suggestions = {item["id"]: item for item in client.get("/api/documents/legacy-doc-1/suggestions").json()["items"]}
        assert {identifier: item["decision"] for identifier, item in suggestions.items()} == decisions
        assert all(item["decided_at"] is None for item in suggestions.values())
        assert all((item["parameters"], item["standards"], item["uncertainty_reason"]) == ([], [], None) for item in suggestions.values())
        assert suggestions["s-gate-rejected"]["validation_errors"] == ["quote_not_in_source"] and suggestions["s-gate-rejected"]["requirement_id"] is None
        detail = client.get("/api/requirements/legacy-req-2").json()
        assert (detail["requirement"]["human_edited"], detail["suggestion"]["decision"], detail["suggestion"]["decided_at"]) == (False, "pending", None)
    assert sorted(name for name in directory_names(path) if ".v2.db" in name) == [Path(result["backup_path"]).name]


def test_version_3_database_is_upgraded_to_4_on_startup_and_evidence_and_review_work_afterwards(tmp_path, monkeypatch, caplog):
    """版本 3 的库（候选字段之后、证据模型之前的结构）启动时升到 4：只执行 evidence_compliance，备份名带着迁移前的 v3。

    多出证据与符合性建议的 4 张表（evidence_fts 连同 5 张影子表）和 1 个索引；requirements 多 approved_at（不回填：旧行都是 NULL，
    已批准的旧行也是）；analysis_jobs 多 input_json（旧任务是 {}）。原有的行除了行尾多出的这两列，其余不变。之后证据接口与评审接口可用。
    """
    path = tmp_path / "version3.db"
    create_pre_migration_db(path)
    assert migrate(path, MIGRATIONS[:3])["to_version"] == 3
    with closing(connect(path)) as conn:
        conn.execute(
            "INSERT INTO analysis_jobs(id, job_type, document_id, requirement_id, mode, status, attempt, cancel_requested, units_total, input_hash, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("legacy-job-1", "extraction", "legacy-doc-1", None, "rules", "needs_review", 1, 0, 0, "0" * 64, "2026-12-08T00:00:00+00:00"),
        )
        conn.commit()
    before = dump_state(path)
    assert before["user_version"] == 3 and not {"evidence_items", "compliance_suggestions"} & set(before)
    use_database(monkeypatch, path)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        with TestClient(app) as client:  # 启动即迁移
            assert client.get("/api/health").json()["status"] == "ok"
    lines = [record.getMessage() for record in caplog.records if record.name == "uvicorn.error"]
    assert len(lines) == 1 and f"数据库已从版本 3 升级到 {LATEST}（evidence_compliance）" in lines[0]
    backups = [name for name in directory_names(path) if ".v3.db" in name]
    assert len(backups) == 1 and backups[0].endswith(".v3.db") and Path(lines[0].split("迁移前备份：", 1)[1]) == backup_directory(path) / backups[0]
    backup = backup_directory(path) / backups[0]
    assert version_of(backup) == 3 and dump_state(backup) == before  # 备份里是迁移前的版本 3
    after = dump_state(path)
    assert after["user_version"] == LATEST
    with closing(sqlite3.connect(path)) as conn:
        objects = {(row[0], row[1]) for row in conn.execute("SELECT type, name FROM sqlite_master")}
        assert {("table", name) for name in (*EVIDENCE_TABLES, *sorted(EVIDENCE_SHADOW_TABLES))} <= objects and {("index", name) for name in INDEXES + JOB_INDEXES + EVIDENCE_INDEXES} <= objects
        assert {name for kind, name in objects if kind == "table"} == set(BASE_TABLES + JOB_TABLES + EVIDENCE_TABLES) | SHADOW_TABLES | EVIDENCE_SHADOW_TABLES | {"sqlite_sequence"}
        requirement_columns = [row[1] for row in conn.execute("PRAGMA table_info(requirements)")]
        job_columns = [row[1] for row in conn.execute("PRAGMA table_info(analysis_jobs)")]
    assert requirement_columns[-4:] == ["standards_json", "uncertainty_reason", "human_edited", "approved_at"] and job_columns[-1] == "input_json"
    # 旧需求行只在行尾多一列批准时间：全部是 NULL，已批准的 legacy-req-1 也不回填。其余表原样（版本 3 的库已经有 3 号迁移加的列）。
    assert after["requirements"] == [(*row, None) for row in before["requirements"]]
    assert [row[-1] for row in after["requirements"]] == [None] * len(REQUIREMENT_IDS) and "legacy-req-1" in {row[0] for row in after["requirements"]}
    for table in (*(name for name in BASE_TABLES if name != "requirements"), *SHADOW_TABLES):
        assert after[table] == before[table], table
    # 旧任务行只在行尾多一列任务输入，值是 {}；调用记录不变。
    assert after["analysis_jobs"] == [(*row, "{}") for row in before["analysis_jobs"]] and after["analysis_runs"] == before["analysis_runs"] == []
    for table in EVIDENCE_TABLES:  # 新表里没有任何行（FTS5 的影子表只在 _config 里记下建表语句）
        assert dump_state(path)[table] == [], table
    with TestClient(app) as client:  # 此时已是最新版本：启动不再迁移，也不再产生备份
        created = client.post("/api/evidence", json={"kind": "product_data", "title": "S13-240 产品数据", "content": "S13-240 型变压器额定容量 240 MVA。", "source_ref": "产品样本 第 3 页", "scope": {"型号": "S13-240"}, "valid_from": "2026-01-01"})
        assert created.status_code == 201, created.text
        assert client.get("/api/evidence").json()["items"][0]["id"] == created.json()["id"]
        assert client.post("/api/evidence", json={"kind": "magic", "title": "非法类型", "content": "正文", "source_ref": "来源"}).status_code == 422
        # 批准一条旧需求：这次进入批准状态，批准时间从此有值；离开批准状态时清空
        approved = client.patch("/api/requirements/legacy-req-3", json={"compliance_status": "met", "workflow_state": "approved"})
        assert approved.status_code == 200 and approved.json()["requirement"]["revision"] == 3 and "approved_at" not in approved.json()["requirement"]
        with closing(connect()) as conn:
            assert conn.execute("SELECT approved_at FROM requirements WHERE id = 'legacy-req-3'").fetchone()[0] is not None
            assert conn.execute("SELECT input_json FROM analysis_jobs WHERE id = 'legacy-job-1'").fetchone()[0] == "{}"
        detail = client.get("/api/requirements/legacy-req-3").json()
        assert review_fields(detail["requirement"]) == ("met", "approved", "李工", "", 3)
        assert detail["compliance_suggestions"] == [] and detail["compliance_job"] is None
        assert client.get("/api/requirements/legacy-req-3/compliance-suggestions").json() == {"items": []}
        assert client.post("/api/analysis/jobs", json={"document_id": "legacy-doc-1", "mode": "rules"}).status_code == 201
        assert client.patch("/api/requirements/legacy-req-3", json={"workflow_state": "in_review"}).status_code == 200
        with closing(connect()) as conn:
            assert conn.execute("SELECT approved_at FROM requirements WHERE id = 'legacy-req-3'").fetchone()[0] is None
    assert [name for name in directory_names(path) if ".v3.db" in name] == backups


def test_backup_reflects_the_pre_migration_state(tmp_path, monkeypatch):
    path = tmp_path / "pre.db"
    create_pre_migration_db(path)
    use_database(monkeypatch, path)
    before = dump_state(path)
    with TestClient(app) as client:
        assert client.get("/api/health").json()["status"] == "ok"
    names = directory_names(path)
    assert len(names) == 1 and names[0].startswith(f"{path.name}.") and names[0].endswith(".v0.db")
    backup = backup_directory(path) / names[0]
    assert dump_state(backup) == before  # 14 张表的结构和数据与迁移前逐行相同，含 FTS5 影子表
    assert version_of(backup) == 0
    assert directory_names(path) == names  # 打开备份核对没有留下 -wal / -shm


def test_backup_contains_committed_changes_that_are_still_in_the_write_ahead_log(tmp_path):
    """备份时 WAL 里还有没落盘的已提交写入：副本必须包含它们。只复制主库文件的实现在这里会露馅（库里 401 行，它只有 1 行）。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint = 0")  # 连接不关、不落盘：下面提交的行只存在于 -wal 里
        writer.executemany("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(?,?,?,?)", [(None, "probe", f"第 {index} 行", "2026-12-01T00:00:00+00:00") for index in range(400)])
        writer.commit()
        assert (path.parent / f"{path.name}-wal").stat().st_size > 0
        current = dump_state(path)  # 经 WAL 读到的当前状态
        assert len(current["audit_events"]) == 401
        result = migrate(path)
        assert dump_state(result["backup_path"]) == current
    assert version_of(result["backup_path"]) == 0


def test_backup_file_name_carries_the_version_that_is_actually_inside_the_copy(tmp_path, monkeypatch):
    """备份不在锁里：复制之前另一个实例可能已经提交了迁移。文件名里的版本号必须与副本内容一致，不能沿用备份前读到的那个。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    real_copy, raced = migrations_module._copy_pages, []

    def copy_after_the_other_instance_committed(source, target):
        if not raced:  # 这个实例刚建好临时文件、还没开始复制：让「另一个实例」抢先完成迁移（它自己的备份走真实的复制）
            raced.append(1)
            monkeypatch.setattr(migrations_module, "_copy_pages", real_copy)
            migrate(path)
        real_copy(source, target)

    monkeypatch.setattr(migrations_module, "_copy_pages", copy_after_the_other_instance_committed)
    result = migrate(path)
    assert len(raced) == 1
    assert result["applied"] == [] and (result["from_version"], result["to_version"]) == (LATEST, LATEST)  # 拿到写锁时另一个实例已经迁移完
    assert Path(result["backup_path"]).name.endswith(f".v{LATEST}.db") and version_of(result["backup_path"]) == LATEST
    items = list_backups(path)
    assert sorted(item["version"] for item in items) == [0, LATEST]  # 另一个实例的 v0 备份，和这一份内容其实是版本 1 的备份
    assert all(version_of(Path(item["path"])) == item["version"] for item in items)  # 清单报的版本与每个文件里的实际版本一致


@pytest.mark.parametrize("stale_after", [None, 0], ids=["刚留下的半截文件", "过期（一小时以前）的半截文件"])
def test_backup_interrupted_by_a_killed_process_is_never_mistaken_for_a_backup(tmp_path, monkeypatch, stale_after):
    """复制途中进程被硬结束：留下的只能是 .partial 临时文件——不进备份清单、不占保留份数；过期之后在下一次备份前清掉。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    fakes = [place(path, f"legacy.db.2020010{day}T000000_000000Z.v0.db") for day in range(1, 6)]
    assert kill_while_copying(path) == 1
    leftovers = [name for name in directory_names(path) if name not in {item.name for item in fakes}]
    assert leftovers and all(".partial" in name for name in leftovers)  # 留下的只是临时文件（可能还带着 -journal）
    restored = tmp_path / "restored" / "legacy.db"
    restored.parent.mkdir()
    shutil.copyfile(backup_directory(path) / leftovers[0], restored)  # 按 README 回退的做法：把这份文件复制过去再打开
    with closing(sqlite3.connect(restored)) as conn, pytest.raises(sqlite3.OperationalError, match="no such table"):
        conn.execute("SELECT COUNT(*) FROM audit_events")  # 半截文件里连表都没有：当成备份拿去回退会得到一个空库
    assert [Path(item["path"]).name for item in list_backups(path)] == [item.name for item in reversed(fakes)]  # 半截文件不在备份清单里
    assert status(path)["pending"] == PENDING  # 库本身没有受影响
    if stale_after is not None:
        monkeypatch.setattr(migrations_module, "STALE_PARTIAL_SECONDS", stale_after)
    result = migrate(path)
    assert result["applied"] == ALL_APPLIED and result["warnings"] == []
    # 默认保留 5 份：半截文件不占名额，被清理的只有最旧的那份假备份
    assert [Path(item["path"]).name for item in list_backups(path)] == [Path(result["backup_path"]).name, *(item.name for item in reversed(fakes[1:]))]
    assert [name for name in directory_names(path) if ".partial" in name] == ([] if stale_after is not None else leftovers)


def test_undeletable_stale_copy_is_only_a_warning(tmp_path, monkeypatch):
    """过期的 .partial 删不掉（例如被别的程序占着）：迁移照常进行，只记一条警告；它不会被当成备份。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    stale = place(path, "legacy.db.20191231T000000_000000Z.partial", b"half a copy")
    monkeypatch.setattr(migrations_module, "STALE_PARTIAL_SECONDS", 0)
    real_unlink = Path.unlink

    def stubborn(self, *args, **kwargs):
        if self == stale:
            raise PermissionError("模拟文件被占用，删不掉")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", stubborn)
    result = migrate(path)
    assert result["applied"] == ALL_APPLIED
    assert result["warnings"] == [f"清理没复制完的备份文件失败 {stale.name}：PermissionError: 模拟文件被占用，删不掉"]
    assert stale.exists() and [Path(item["path"]).name for item in list_backups(path)] == [Path(result["backup_path"]).name]


def test_running_twice_changes_nothing_and_makes_no_new_backup(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy.db"
    create_pre_migration_db(legacy)
    migrate(legacy)
    before, names = dump_state(legacy), directory_names(legacy)
    assert len(names) == 1 and names[0].endswith(".v0.db")
    assert migrate(legacy) == UPTODATE
    assert dump_state(legacy) == before and directory_names(legacy) == names
    fresh = tmp_path / "fresh" / "fresh.db"
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(fresh))
    assert init_database() == FRESH
    assert init_database() == UPTODATE
    assert not backup_directory(fresh).exists()


@pytest.mark.parametrize("registry, expected", [
    ((Migration(1, "broken", broken),), "迁移 1（broken）失败"),
    (MIGRATIONS + (Migration(NEXT, "broken", broken),), f"迁移 {NEXT}（broken）失败"),
], ids=["失败的迁移排在第 1 位", "失败的迁移排在基线之后"])
def test_failed_migration_rolls_back_everything_and_keeps_the_backup(tmp_path, registry, expected):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)
    with pytest.raises(MigrationError, match=expected) as excinfo:
        migrate(path, registry)
    assert "版本 0" in str(excinfo.value)
    assert dump_state(path) == before  # 结构、版本、14 张表的数据都与迁移前完全相同
    names = directory_names(path)
    assert len(names) == 1 and names[0].endswith(".v0.db")
    assert dump_state(backup_directory(path) / names[0]) == before
    assert migrate(path)["to_version"] == LATEST  # 失败不留下痕迹：之后用真实的迁移能成功升级


def test_failed_migration_also_rolls_back_what_earlier_migrations_created(tmp_path):
    """旧库 A 上基线真的建了 4 张表、补了列：后面的迁移失败时，这些也必须一起撤销——全部待执行的迁移在同一个事务里。"""
    path = tmp_path / "mvp.db"
    create_mvp_db(path)
    before = dump_state(path)
    assert not {"document_blocks", "extraction_runs", "block_verdicts", "requirement_suggestions"} & set(before)
    with pytest.raises(MigrationError, match=f"迁移 {NEXT}（broken）失败，数据库已回到版本 0"):
        migrate(path, MIGRATIONS + (Migration(NEXT, "broken", broken),))
    assert dump_state(path) == before
    assert migrate(path)["applied"] == ALL_APPLIED


def test_failed_attempt_keeps_its_backup_and_prunes_nothing(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    older = place(path, "legacy.db.20200101T000000_000000Z.v0.db", b"older backup")
    monkeypatch.setenv("CYBERTRON_BACKUP_KEEP", "1")
    with pytest.raises(MigrationError, match=f"迁移 {NEXT}（broken）失败"):
        migrate(path, MIGRATIONS + (Migration(NEXT, "broken", broken),))
    names = [Path(item["path"]).name for item in list_backups(path)]
    assert len(names) == 2 and names[1] == older.name  # 失败的尝试留下自己那份备份，也不清理别的
    assert older.read_bytes() == b"older backup"
    result = migrate(path)  # 迁移成功之后才按保留份数清理
    assert result["warnings"] == []
    assert [Path(item["path"]).name for item in list_backups(path)] == [Path(result["backup_path"]).name]


def test_repeated_failed_attempts_do_not_pile_up_identical_backups(tmp_path, monkeypatch):
    """迁移反复失败：每次尝试都先留下一份完整的迁移前备份，而数据库没有变，这些备份逐字节相同——只留最新的一份。
    内容不同的旧备份不因失败被清掉（按份数清理要等迁移成功），大小相同但内容不同的更不能当成重复。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)
    monkeypatch.setenv("CYBERTRON_BACKUP_KEEP", "1")
    with pytest.raises(MigrationError, match=f"迁移 {NEXT}（broken）失败"):
        migrate(path, MIGRATIONS + (Migration(NEXT, "broken", broken),))
    first = Path(list_backups(path)[0]["path"])
    assert b"legacy-req-1" in first.read_bytes()
    altered = first.read_bytes().replace(b"legacy-req-1", b"legacy-req-9", 1)
    twin = place(path, "legacy.db.20200102T000000_000000Z.v0.db", altered)  # 大小相同、内容不同
    different = place(path, "legacy.db.20200101T000000_000000Z.v0.db", b"backup of some other state")
    for _ in range(10):
        with pytest.raises(MigrationError, match=f"迁移 {NEXT}（broken）失败"):
            migrate(path, MIGRATIONS + (Migration(NEXT, "broken", broken),))
    assert dump_state(path) == before
    others = {twin.name, different.name}
    kept = [item for item in list_backups(path) if Path(item["path"]).name not in others]
    assert len(kept) == 1 and len(list_backups(path)) == 3  # 11 份内容相同的只剩最新的一份
    assert dump_state(Path(kept[0]["path"])) == before  # 留下的就是迁移前的状态
    assert different.read_bytes() == b"backup of some other state"
    assert twin.read_bytes() == altered


def test_backup_left_by_an_attempt_killed_midway_is_not_duplicated_by_the_next_one(tmp_path):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)
    assert kill_inside_the_migration(path) == 1
    assert [item["version"] for item in list_backups(path)] == [0]  # 被结束的那次已经留下一份完整的迁移前备份
    result = migrate(path)  # 事务被中断的那次没有留下任何改动，之后照常迁移
    assert result["applied"] == ALL_APPLIED
    state = dump_state(path)
    assert state["user_version"] == LATEST and "half_done" not in state
    items = list_backups(path)  # 新备份与被结束那次留下的逐字节相同：只留最新的这一份
    assert len(items) == 1 and Path(items[0]["path"]) == Path(result["backup_path"])
    assert dump_state(Path(items[0]["path"])) == before


def test_undeletable_identical_copy_is_only_a_warning(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    with pytest.raises(MigrationError):
        migrate(path, MIGRATIONS + (Migration(NEXT, "broken", broken),))
    first = Path(list_backups(path)[0]["path"])
    real_unlink = Path.unlink

    def stubborn(self, *args, **kwargs):
        if self == first:
            raise PermissionError("模拟旧备份被占用，删不掉")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", stubborn)
    result = migrate(path)
    assert result["applied"] == ALL_APPLIED and result["backup_path"] is not None  # 清理失败不影响已经成功的迁移
    assert result["warnings"] == [f"清理内容相同的旧备份失败 {first.name}：PermissionError: 模拟旧备份被占用，删不掉"]
    assert first.exists() and len(list_backups(path)) == 2


def test_startup_fails_when_a_migration_fails(tmp_path, monkeypatch, caplog):
    path = tmp_path / "broken" / "broken.db"
    use_database(monkeypatch, path)
    with monkeypatch.context() as patched:
        patched.setattr(migrations_module, "MIGRATIONS", MIGRATIONS + (Migration(NEXT, "broken", broken),))
        with pytest.raises(MigrationError, match=f"迁移 {NEXT}（broken）失败"):
            with TestClient(app):
                pass
    assert dump_state(path) == {"user_version": 0, "schema": []}  # 没有失败迁移建的 half_done，也没有基线建的表；版本仍是 0
    assert not backup_directory(path).exists()  # 全新库不备份
    # 迁移修好以后，同一个应用对象照常启动，日志写明全新库没有备份
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        with TestClient(app) as client:
            assert client.get("/api/health").json()["status"] == "ok"
    assert f"数据库已从版本 0 升级到 {LATEST}（{'、'.join(ALL_APPLIED)}）；迁移前备份：无（全新库）" in caplog.text


def test_migration_that_uses_executescript_is_rejected_and_rolled_back(tmp_path):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)
    with pytest.raises(MigrationError, match="executescript") as excinfo:
        migrate(path, MIGRATIONS + (Migration(NEXT, "sneaky", uses_executescript),))
    assert type(excinfo.value.__cause__) is AttributeError  # MigrationConnection 不提供 executescript：它会先提交挂起的事务
    assert dump_state(path) == before


@pytest.mark.parametrize("statement", ["COMMIT", "END", "ROLLBACK", "BEGIN", "SAVEPOINT inside", "RELEASE inside", "  /* 注释 */ COMMIT", "-- 注释\nCOMMIT"])
def test_migration_cannot_end_the_transaction_itself(tmp_path, statement):
    """迁移函数自己提交或回滚会让「任一步失败整体回滚」失效：事务控制语句在执行之前就被拒绝，建的表仍在事务里，整体回滚。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)
    with pytest.raises(MigrationError, match=f"迁移 {NEXT}（ends-the-transaction）失败，数据库已回到版本 0") as excinfo:
        migrate(path, MIGRATIONS + (Migration(NEXT, "ends-the-transaction", creates_table_then(statement)),))
    assert "迁移函数不能自己开始、提交或回滚事务" in str(excinfo.value)
    assert dump_state(path) == before


def test_migration_connection_hands_out_results_but_not_the_raw_connection(tmp_path):
    conn = connect(tmp_path / "wrapper.db")
    try:
        conn.execute("BEGIN IMMEDIATE")
        handed = migrations_module.MigrationConnection(conn)
        cursor = handed.execute("SELECT 1 AS value")
        assert cursor.fetchone()["value"] == 1 and [tuple(row) for row in handed.execute("SELECT 2 UNION ALL SELECT 3")] == [(2,), (3,)]
        with handed.execute("SELECT 4 AS value") as inside:  # with 语句拿到的也是包装后的游标，不是原始游标
            assert type(inside) is migrations_module.MigrationCursor and inside.fetchone()["value"] == 4
        for name in ("connection", "execute", "executemany", "executescript"):
            assert not hasattr(cursor, name), name  # 这些属性会绕回裸连接或跳过检查
        assert not hasattr(handed, "executescript")
        conn.rollback()
    finally:
        conn.close()


def test_statement_that_ends_the_transaction_despite_the_screen_is_still_detected(tmp_path, monkeypatch):
    """事务控制语句靠文本识别拦截；万一有写法漏掉，还有第二道检查：语句执行完发现事务已经没了就停下。"""
    conn = connect(tmp_path / "wrapper.db")
    try:
        conn.execute("BEGIN IMMEDIATE")
        handed = migrations_module.MigrationConnection(conn)
        monkeypatch.setattr(migrations_module, "_TRANSACTION_CONTROL", re.compile(r"(?!x)x"))  # 模拟文本识别漏掉了这种写法
        with pytest.raises(MigrationError, match="迁移函数结束了事务"):
            handed.execute("COMMIT")
        assert not conn.in_transaction  # 已经发生的这一条拦不住，但检查到了：之后的语句不会执行
    finally:
        conn.close()


def reaches_around_the_wrapper(conn):
    conn.execute("SELECT 1").connection.executescript("CREATE TABLE sneaky (id TEXT PRIMARY KEY);")


def test_migration_cannot_reach_the_raw_connection_through_the_cursor(tmp_path):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)
    with pytest.raises(MigrationError, match=f"迁移 {NEXT}（reaches-around）失败，数据库已回到版本 0") as excinfo:
        migrate(path, MIGRATIONS + (Migration(NEXT, "reaches-around", reaches_around_the_wrapper),))
    assert type(excinfo.value.__cause__) is AttributeError and "connection" in str(excinfo.value.__cause__)
    assert dump_state(path) == before


def ends_the_transaction_behind_the_migrator(conn):
    conn.execute("CREATE TABLE half_done (id TEXT PRIMARY KEY)")
    conn._conn.execute("COMMIT")  # 故意绕开 MigrationConnection（迁移函数不该这样写）：看迁移器的报错是否如实
    raise sqlite3.OperationalError("模拟后续步骤失败")


def test_failure_after_the_transaction_was_ended_is_not_reported_as_rolled_back(tmp_path):
    """迁移私下结束了事务再失败：数据库确实没有回到迁移前，报错不能说「已回到」，要指向迁移前备份。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)
    with pytest.raises(MigrationError, match=f"迁移 {NEXT}（behind-the-migrator）失败") as excinfo:
        migrate(path, MIGRATIONS + (Migration(NEXT, "behind-the-migrator", ends_the_transaction_behind_the_migrator),))
    message = str(excinfo.value)
    assert "失败，无法确认数据库已回到版本 0（失败时事务已经被结束），请用迁移前备份恢复：" in message  # 没有谎称已经回滚
    assert "失败，数据库已回到版本" not in message
    names = directory_names(path)
    assert len(names) == 1 and names[0].endswith(".v0.db") and names[0] in message  # 指向迁移前备份
    state = dump_state(path)
    assert "half_done" in state and state["user_version"] == 0  # 报错说的与事实一致：确实没有回到迁移前
    assert dump_state(backup_directory(path) / names[0]) == before  # 指给用户的那份备份才是迁移前的状态


def test_failure_after_the_transaction_was_ended_on_a_fresh_database_tells_the_user_to_check_it(tmp_path):
    path = tmp_path / "fresh" / "fresh.db"
    with pytest.raises(MigrationError, match="无法确认数据库已回到版本 0（失败时事务已经被结束），请先检查数据库"):
        migrate(path, MIGRATIONS + (Migration(NEXT, "behind-the-migrator", ends_the_transaction_behind_the_migrator),))
    assert not backup_directory(path).exists()  # 全新库没有备份可指


def ends_the_transaction_then_keeps_going(conn):
    conn.execute("CREATE TABLE first_half (id TEXT PRIMARY KEY)")
    conn._conn.execute("COMMIT")  # 故意绕开 MigrationConnection（迁移函数不该这样写）
    conn.execute("CREATE TABLE second_half (id TEXT PRIMARY KEY)")  # 事务已经没了：这条不能落库


def test_statements_after_a_privately_ended_transaction_are_stopped_before_they_run(tmp_path):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    with pytest.raises(MigrationError, match=f"迁移 {NEXT}（keeps-going）失败，无法确认数据库已回到版本 0") as excinfo:
        migrate(path, MIGRATIONS + (Migration(NEXT, "keeps-going", ends_the_transaction_then_keeps_going),))
    assert "迁移函数结束了事务，已经停止执行后面的语句" in str(excinfo.value)
    state = dump_state(path)
    assert "first_half" in state and "second_half" not in state  # 私下提交掉的那部分拦不住（已经落库），但之后的语句一条都没执行


def commits_and_returns(conn):
    conn.execute("CREATE TABLE half_done (id TEXT PRIMARY KEY)")
    conn._conn.execute("COMMIT")  # 故意绕开 MigrationConnection（迁移函数不该这样写），然后正常返回


def test_migration_that_privately_commits_is_not_reported_as_success(tmp_path):
    """迁移自己提交后正常返回：改动已落库而版本号没写，不能当作迁移成功继续往下走，要如实报错并指向迁移前备份。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    with pytest.raises(MigrationError, match=f"迁移 {NEXT}（commits-and-returns）失败，无法确认数据库已回到版本 0") as excinfo:
        migrate(path, MIGRATIONS + (Migration(NEXT, "commits-and-returns", commits_and_returns),))
    names = directory_names(path)
    assert len(names) == 1 and names[0] in str(excinfo.value)
    state = dump_state(path)
    assert "half_done" in state and state["user_version"] == 0  # 与报错一致：没有当作成功，版本号没有前进


def test_apply_all_skips_migrations_another_process_already_committed(tmp_path):
    path = tmp_path / "fresh.db"
    migrate(path)
    with closing(connect(path)) as conn:
        assert _apply_all(conn, (Migration(1, "already", never),)) == []  # 拿到写锁后发现版本已到：不执行迁移函数
        assert current_version(conn) == LATEST


def test_backup_failure_aborts_the_migration(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)

    def failing_copy(source, target):
        raise sqlite3.OperationalError("模拟备份失败")

    monkeypatch.setattr(migrations_module, "_copy_pages", failing_copy)
    with pytest.raises(MigrationError, match="备份失败，未执行迁移") as excinfo:
        migrate(path)
    assert "模拟备份失败" in str(excinfo.value)
    assert dump_state(path) == before
    assert directory_names(path) == []  # 半截的副本被删掉，目录里没有残留文件


def test_copy_interrupted_by_keyboard_interrupt_leaves_nothing_behind(tmp_path, monkeypatch):
    """Ctrl+C 打断复制：异常原样抛出（不是 MigrationError），已经写了一半的临时文件照样清掉。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)

    def interrupted_copy(source, target):
        source.backup(target, pages=5)
        raise KeyboardInterrupt()

    monkeypatch.setattr(migrations_module, "_copy_pages", interrupted_copy)
    with pytest.raises(KeyboardInterrupt):
        migrate(path)
    assert directory_names(path) == []
    assert dump_state(path) == before and status(path)["pending"]


def test_publishing_the_backup_retries_while_the_file_is_temporarily_busy(tmp_path, monkeypatch):
    """刚写完的文件可能被别的程序暂时占着（Windows 上例如杀毒软件扫描新文件）：改名失败时稍等重试，不让一次暂时占用变成启动失败；一直不行才报备份失败。"""
    real_replace, attempts = os.replace, []

    def busy_twice(source, target):
        attempts.append(1)
        if len(attempts) <= 2:
            raise PermissionError(32, "模拟文件正被别的程序占着")
        real_replace(source, target)

    def always_busy(source, target):
        raise PermissionError(32, "模拟文件一直被占着")

    monkeypatch.setattr(migrations_module, "RENAME_RETRY_SECONDS", 0)
    monkeypatch.setattr(os, "replace", busy_twice)
    transient, stuck = tmp_path / "transient" / "legacy.db", tmp_path / "stuck" / "legacy.db"
    create_pre_migration_db(transient)
    create_pre_migration_db(stuck)
    result = migrate(transient)
    assert len(attempts) == 3 and result["applied"] == ALL_APPLIED  # 前两次被占着，第三次改名成功
    assert directory_names(transient) == [Path(result["backup_path"]).name]
    monkeypatch.setattr(os, "replace", always_busy)
    with pytest.raises(MigrationError, match="备份失败，未执行迁移"):
        migrate(stuck)
    assert directory_names(stuck) == [] and list_backups(stuck) == [] and status(stuck)["version"] == 0  # 临时文件清掉，库没有动


def test_corrupt_backup_copy_is_discarded(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)

    def garbage_copy(source, target):
        """不复制页面，往副本文件里写一段不是数据库的字节。"""
        Path(target.execute("PRAGMA database_list").fetchone()[2]).write_bytes(b"this is not a sqlite database" * 64)

    monkeypatch.setattr(migrations_module, "_copy_pages", garbage_copy)
    with pytest.raises(MigrationError, match="备份失败，未执行迁移") as excinfo:
        migrate(path)
    assert "not a database" in str(excinfo.value)  # 是副本的 quick_check 没通过
    assert dump_state(path) == before
    assert directory_names(path) == []  # 坏副本被删除


def test_backup_copy_that_is_corrupt_behind_its_header_is_discarded(tmp_path, monkeypatch):
    """副本的文件头完好、后面的页坏了：读 user_version 发现不了，只有 quick_check 能拦下；坏副本不能改成正式文件名。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)
    real_copy = migrations_module._copy_pages

    def copy_then_damage_a_page(source, target):
        real_copy(source, target)
        damaged = Path(target.execute("PRAGMA database_list").fetchone()[2])
        page_size = target.execute("PRAGMA page_size").fetchone()[0]
        with damaged.open("r+b") as handle:
            handle.seek(page_size * 2)  # 第 3 页整页清零
            handle.write(b"\0" * page_size)
        assert target.execute("PRAGMA user_version").fetchone()[0] == 0  # 光读版本号看不出问题

    monkeypatch.setattr(migrations_module, "_copy_pages", copy_then_damage_a_page)
    with pytest.raises(MigrationError, match="备份失败，未执行迁移") as excinfo:
        migrate(path)
    assert "备份副本校验未通过" in str(excinfo.value)
    assert dump_state(path) == before
    assert directory_names(path) == []  # 坏副本被删除，不会出现在备份清单里


def test_leftover_of_a_failed_backup_is_not_a_backup_and_is_named_in_the_error(tmp_path, monkeypatch):
    """备份失败、连清理也失败：留下的坏副本不能被当成备份，报错里要点名它（不是悄悄吞掉）。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)

    def garbage_copy(source, target):
        Path(target.execute("PRAGMA database_list").fetchone()[2]).write_bytes(b"this is not a sqlite database" * 64)

    real_unlink = Path.unlink

    def stubborn(self, *args, **kwargs):  # backups/ 下的文件都删不掉（例如被别的程序占着）
        if self.parent == backup_directory(path):
            raise PermissionError("模拟文件被占用，删不掉")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(migrations_module, "_copy_pages", garbage_copy)
    monkeypatch.setattr(Path, "unlink", stubborn)
    with pytest.raises(MigrationError, match="备份失败，未执行迁移") as excinfo:
        migrate(path)
    leftovers = directory_names(path)
    assert len(leftovers) == 1 and leftovers[0].endswith(".partial")
    assert leftovers[0] in str(excinfo.value)  # 报错里点名：它不是备份，可以直接删除
    assert list_backups(path) == []  # 坏副本不会被当成备份
    assert dump_state(path) == before


def test_unwritable_backup_location_aborts_the_migration(tmp_path):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)
    occupied = backup_directory(path)
    occupied.write_bytes(b"not a directory")
    with pytest.raises(MigrationError, match="备份失败，未执行迁移"):
        migrate(path)  # 不打补丁的真实失败：backups 这个位置被一个普通文件占着
    assert dump_state(path) == before
    assert occupied.read_bytes() == b"not a directory"


def test_existing_backup_file_is_neither_overwritten_nor_deleted(tmp_path, monkeypatch):
    """备份文件名撞上已有文件（微秒级时间戳重样）：报备份失败、不迁移，已有的那份备份一个字节都不能动。"""
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 10, 8, 15, 30, 123456, tzinfo=timezone.utc)

    monkeypatch.setattr(migrations_module, "datetime", FrozenDatetime)
    existing = place(path, "legacy.db.20261210T081530_123456Z.v0.db", b"an earlier backup that must survive")
    with pytest.raises(MigrationError, match="备份失败，未执行迁移") as excinfo:
        migrate(path)
    assert "备份文件已存在" in str(excinfo.value)
    assert existing.read_bytes() == b"an earlier backup that must survive"
    assert directory_names(path) == [existing.name]
    assert dump_state(path) == before


@pytest.mark.parametrize("keep, kept_days", [(3, (5, 4)), (None, (5, 4, 3, 2))], ids=["CYBERTRON_BACKUP_KEEP=3", "默认保留 5 份"])
def test_backup_keep_limits_the_number_of_backups(tmp_path, monkeypatch, keep, kept_days):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    untouched = [place(path, name) for name in ("other.db.20191231T235959_000000Z.v0.db", "notes.txt", "legacy.db.20191231T235959_000000Z.v0.db-wal")]
    for day in range(1, 6):
        place(path, f"legacy.db.2020010{day}T000000_000000Z.v0.db")
    if keep is not None:
        monkeypatch.setenv("CYBERTRON_BACKUP_KEEP", str(keep))
    result = migrate(path)
    assert result["to_version"] == LATEST and result["warnings"] == []
    expected = [Path(result["backup_path"]).name] + [f"legacy.db.2020010{day}T000000_000000Z.v0.db" for day in kept_days]
    assert expected[0].endswith(".v0.db")
    assert [Path(item["path"]).name for item in list_backups(path)] == expected  # 最新的真实备份在前，其后是保留下来的假备份
    assert all(item.read_bytes() == b"placeholder" for item in untouched)  # 别的数据库的备份、无关文件、残留的 -wal 都不动
    assert directory_names(path) == sorted([*expected, *(item.name for item in untouched)])  # 超出份数的旧备份已删除


def test_prune_failure_is_only_a_warning(tmp_path, monkeypatch, caplog):
    """旧备份删不掉：迁移已经成功，不能报错；失败只记进返回值的 warnings，启动时逐条写成警告日志。"""
    stale_names = {f"legacy.db.2020010{day}T000000_000000Z.v0.db" for day in (1, 2)}
    real_unlink = Path.unlink

    def stubborn(self, *args, **kwargs):
        if self.name in stale_names:
            raise PermissionError("模拟旧备份被占用，删不掉")
        return real_unlink(self, *args, **kwargs)

    def legacy_with_stale_backups(path):
        create_pre_migration_db(path)
        for name in stale_names:
            place(path, name, b"older backup")

    monkeypatch.setenv("CYBERTRON_BACKUP_KEEP", "1")
    monkeypatch.setattr(Path, "unlink", stubborn)
    direct = tmp_path / "direct" / "legacy.db"
    legacy_with_stale_backups(direct)
    result = migrate(direct)
    assert result["applied"] == ALL_APPLIED and result["to_version"] == LATEST and result["backup_path"] is not None
    assert len(result["warnings"]) == 2 and all(warning.startswith("清理旧备份失败 ") and "PermissionError" in warning for warning in result["warnings"])
    assert len(directory_names(direct)) == 3  # 两份删不掉的旧备份都还在，加上这次的新备份
    started = tmp_path / "started" / "legacy.db"
    legacy_with_stale_backups(started)
    use_database(monkeypatch, started)
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        with TestClient(app) as client:
            assert client.get("/api/health").json()["status"] == "ok"  # 清理失败不影响启动
    assert sum("清理旧备份失败" in record.getMessage() for record in caplog.records if record.name == "uvicorn.error") == 2
    assert status(started)["version"] == LATEST


@pytest.mark.parametrize("value", ["abc", "0", "-1", "2.5", "²"])
def test_invalid_backup_keep_is_reported_before_anything_changes(tmp_path, monkeypatch, value):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    before = dump_state(path)
    monkeypatch.setenv("CYBERTRON_BACKUP_KEEP", value)
    with pytest.raises(MigrationError, match="CYBERTRON_BACKUP_KEEP 取值无效"):
        migrate(path)
    assert dump_state(path) == before
    assert not backup_directory(path).exists()


def test_backup_keep_is_validated_even_when_nothing_is_pending(tmp_path, monkeypatch, capsys):
    """README 写的是「写错时启动明确报错」：库已是最新版本（正式库升级之后的每一次启动）同样要报，不能悄悄放过。"""
    path = tmp_path / "up-to-date.db"
    create_pre_migration_db(path)
    migrate(path)
    before, names = dump_state(path), directory_names(path)
    monkeypatch.setenv("CYBERTRON_BACKUP_KEEP", "abc")
    with pytest.raises(MigrationError, match="CYBERTRON_BACKUP_KEEP 取值无效"):
        migrate(path)
    assert dump_state(path) == before and directory_names(path) == names
    assert main(["migrate", "--db", str(path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "取值无效" in captured.err
    assert main(["status", "--db", str(path)]) == 0  # status 只读，不做这项校验
    assert json.loads(capsys.readouterr().out)["version"] == LATEST
    use_database(monkeypatch, path)
    with pytest.raises(MigrationError, match="CYBERTRON_BACKUP_KEEP 取值无效"):
        with TestClient(app):
            pass
    missing = tmp_path / "nowhere" / "new.db"
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(missing))
    with pytest.raises(MigrationError, match="CYBERTRON_BACKUP_KEEP 取值无效"):
        init_database()
    assert not missing.parent.exists()  # 配置写错时连数据库文件都不创建


def test_database_from_a_newer_program_version_is_rejected_untouched(tmp_path):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    migrate(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
    newer, names = dump_state(path), directory_names(path)
    assert newer["user_version"] == 99 and len(names) == 1
    with pytest.raises(MigrationError, match="更新"):
        migrate(path)
    assert dump_state(path) == newer and directory_names(path) == names
    assert status(path)["version"] == 99 and status(path)["pending"] == []  # status 照常输出；只有 migrate 拒绝


def test_corrupt_database_file_is_reported_and_left_alone(tmp_path, monkeypatch):
    path = tmp_path / "corrupt.db"
    content = random.Random(20261210).randbytes(64 * 1024)
    path.write_bytes(content)
    use_database(monkeypatch, path)
    with pytest.raises(MigrationError, match="无法读取数据库"):
        migrate(path)
    assert path.read_bytes() == content
    with pytest.raises(MigrationError, match="无法读取数据库"):
        with TestClient(app):
            pass
    assert path.read_bytes() == content
    assert [item.name for item in path.parent.iterdir()] == ["corrupt.db"]  # 字节不变；没有备份目录，也没有 -wal / -shm


def test_status_command_reports_version_and_pending_migrations(tmp_path, capsys):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    assert main(["status", "--db", str(path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"database", "exists", "version", "latest", "pending"}
    assert Path(payload["database"]) == path.resolve() and payload["exists"] is True
    assert payload["version"] == 0 and payload["latest"] == LATEST
    assert payload["pending"] == PENDING
    assert [item.name for item in path.parent.iterdir()] == ["legacy.db"]  # 只读：不留 -wal / -shm
    migrate(path)
    assert main(["status", "--db", str(path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["version"] == LATEST and payload["pending"] == []
    missing = tmp_path / "nowhere" / "missing.db"
    assert main(["status", "--db", str(missing)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert Path(payload["database"]) == missing.resolve() and payload["exists"] is False and payload["version"] is None
    assert payload["latest"] == LATEST and payload["pending"] == []
    assert not missing.parent.exists()  # 没有创建文件，也没有创建父目录


def test_migrate_command_upgrades_and_prints_json(tmp_path, capsys, monkeypatch):
    path = tmp_path / "legacy.db"
    create_pre_migration_db(path)
    with monkeypatch.context() as patched:
        patched.setenv("CYBERTRON_BACKUP_KEEP", "0")
        assert main(["migrate", "--db", str(path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "取值无效" in captured.err and captured.err.startswith("失败：")
    assert version_of(path) == 0 and not backup_directory(path).exists()
    assert main(["migrate", "--db", str(path)]) == 0
    captured = capsys.readouterr()
    assert captured.err == "" and len(captured.out.splitlines()) == 1 and captured.out.isascii()
    payload = json.loads(captured.out)
    assert set(payload) == {"database", "from_version", "to_version", "applied", "backup_path", "warnings"}
    assert Path(payload["database"]) == path.resolve()
    assert (payload["from_version"], payload["to_version"], payload["applied"], payload["warnings"]) == (0, LATEST, ALL_APPLIED, [])
    assert payload["backup_path"].endswith(".v0.db") and Path(payload["backup_path"]) == (backup_directory(path) / directory_names(path)[0]).resolve()
    assert main(["migrate", "--db", str(path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["from_version"], payload["to_version"], payload["applied"], payload["backup_path"]) == (LATEST, LATEST, [], None)
    assert len(directory_names(path)) == 1


def test_backups_command_lists_backups_newest_first(tmp_path, capsys):
    path = tmp_path / "legacy.db"
    assert main(["backups", "--db", str(path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"database", "backup_dir", "backups"}
    assert Path(payload["backup_dir"]) == backup_directory(path).resolve() and payload["backups"] == []
    assert not path.exists() and not backup_directory(path).exists()  # 库文件不存在：空列表，不创建库，也不建目录
    create_pre_migration_db(path)
    for day in (1, 2):
        place(path, f"legacy.db.2020010{day}T000000_000000Z.v0.db", b"old")
    real_backup = Path(migrate(path)["backup_path"])
    assert main(["backups", "--db", str(path)]) == 0
    items = json.loads(capsys.readouterr().out)["backups"]
    assert all(set(item) == {"path", "version", "created_at", "size"} for item in items)
    assert [item["version"] for item in items] == [0, 0, 0]
    assert Path(items[0]["path"]) == real_backup.resolve() and items[0]["size"] == real_backup.stat().st_size > 0  # 最新的真实备份在前
    assert [Path(item["path"]).name for item in items[1:]] == ["legacy.db.20200102T000000_000000Z.v0.db", "legacy.db.20200101T000000_000000Z.v0.db"]  # 假备份按时间倒序
    assert [item["size"] for item in items[1:]] == [3, 3]
    assert items[0]["created_at"].endswith("+00:00") and items[0]["created_at"] > items[1]["created_at"] == "2020-01-02T00:00:00+00:00" > items[2]["created_at"]


def test_cli_defaults_to_the_configured_database_and_rejects_bad_usage(tmp_path, capsys):
    configured = Path(os.environ["CYBERTRON_DB_PATH"])  # 隔离夹具给的临时库
    assert configured == (tmp_path / "default.db").resolve() and not configured.exists()
    assert main(["status"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert Path(payload["database"]) == configured and payload["exists"] is False
    assert main(["migrate"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert Path(payload["database"]) == configured and payload["applied"] == ALL_APPLIED and payload["backup_path"] is None
    assert main(["backups"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert Path(payload["database"]) == configured and payload["backups"] == []
    assert version_of(configured) == LATEST and not backup_directory(configured).exists()
    for argv in ([], ["teleport"], ["status", "--db"]):
        with pytest.raises(SystemExit) as excinfo:
            main(argv)
        assert excinfo.value.code == 2
        capsys.readouterr()


def test_registry_is_contiguous_and_uniquely_named():
    assert [item.version for item in MIGRATIONS] == list(range(1, len(MIGRATIONS) + 1))
    assert len({item.name for item in MIGRATIONS}) == len(MIGRATIONS)


@pytest.mark.parametrize("registry", [
    (), (Migration(2, "late", nothing),),
    (Migration(1, "a", nothing), Migration(3, "b", nothing)),
    (Migration(1, "a", nothing), Migration(1, "b", nothing)),
    (Migration(1, "same", nothing), Migration(2, "same", nothing)),
], ids=["清单为空", "版本号不从 1 开始", "版本号不连续", "版本号重复", "名称重复"])
def test_invalid_registry_is_rejected_before_the_database_is_created(tmp_path, registry):
    path = tmp_path / "nowhere" / "invalid.db"
    with pytest.raises(RuntimeError, match="迁移清单"):
        migrate(path, registry)
    assert not path.parent.exists()  # 没有创建数据库文件，连父目录也没有
