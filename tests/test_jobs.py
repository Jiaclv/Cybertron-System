"""持久化分析任务：状态机、检查点与停止、取消、启动恢复、重复提交、预算、并发、调用记录、工作线程和三个任务接口。

工作线程数是隔离夹具给的 0：任务都由测试用 server.jobs.run_job 同步驱动。需要把模型卡在某一次调用上的用例，用 FakeLLM 的 gate
把 run_job 放在后台线程里等；模拟另一个后端进程启动，直接调用 server.jobs.recover_interrupted_jobs()。
测试里替换模型只走一个入口：server.jobs.get_llm。
"""
from __future__ import annotations

import hashlib
import httpx
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import HTTPServer
from pathlib import Path
from typing import Callable

import pytest
from fastapi.testclient import TestClient

import fake_llm_server
import server.db as db_module
import server.jobs as jobs_module
from server import jobs
from server.db import connect, database_path, get_run, init_database, list_requirements, now, transaction
from server.embeddings.local import LocalHashEmbedding
from server.llm.base import LLMError
from server.llm.openai_compatible import OpenAICompatibleLLM
from server.main import app
from server.services import extraction_runs, llm_extraction
from server.services.document_model import Block, DocumentModel, Page
from server.services.documents import _store_blocks
from server.services.extraction_runs import blocks_from_rows, run_extraction
from server.services.llm_extraction import UnitExtraction, unit_input_hash
from server.taxonomy import TAXONOMY_VERSION
from fakes import FakeLLM, requirement, unit_blocks, verdicts_for

PARSER = "docmodel-v1"
TEXTS = ("投标人应提供型式试验报告。卖方应提供备品备件清单。", "质保期不得低于 24 个月。", "额定容量：240 MVA")
FIVE = tuple(f"{index}.1 设备应满足要求{index}。" for index in range(1, 6))
BUSINESS_TABLES = ("requirements", "requirement_suggestions", "extraction_runs", "block_verdicts")
NOTHING = {table: 0 for table in (*BUSINESS_TABLES, "embeddings")}
# 任务对象固定这 28 个字段；文档列表每行的任务摘要是其中 9 个。
JOB_KEYS = {
    "id", "job_type", "document_id", "requirement_id", "mode", "status", "stage", "attempt", "cancel_requested", "error_code", "error",
    "units_done", "units_total", "llm_calls", "prompt_tokens", "completion_tokens", "elapsed_ms", "provider", "model", "prompt_version",
    "reasoning_effort", "input_hash", "retry_of_job_id", "run_id", "result", "created_at", "started_at", "finished_at",
}
SUMMARY_KEYS = {"id", "job_type", "mode", "status", "cancel_requested", "units_done", "units_total", "error_code", "created_at"}
UNCONFIGURED = "LLM 未配置：请选择规则通道，或在 .env 中配置模型后重启"
KEY = "probe-secret-9c1d"
THINKING = "（模型的内部思考）不得出现在调用记录、任务对象或审计里"
CONFIG = {"CYBERTRON_LLM_BASE_URL": "http://127.0.0.1:9/v1", "CYBERTRON_LLM_MODEL": "probe-chat", "CYBERTRON_LLM_API_KEY": KEY}


def api_script(user: str) -> dict:
    """按块文本前缀给出通过校验的建议：型式试验报告、额定容量。"""
    requirements = []
    for block_id, info in unit_blocks(user).items():
        if info["text"].startswith("投标人应提供型式试验报告"):
            requirements.append(requirement(block_id, "投标人应提供型式试验报告。"))
        if info["text"].startswith("额定容量"):
            requirements.append(requirement(block_id, "额定容量：240 MVA"))
    return {"verdicts": verdicts_for(user), "requirements": requirements}


def failing_script(user: str, reason: str = "模型服务返回 503") -> dict:
    raise LLMError(reason)


def wait_until(condition, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError(f"{timeout} 秒内条件没有成立")


def worker_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name.startswith("analysis-worker-")]


def add_document(name: str = "技术协议", texts=TEXTS, kinds=None, with_blocks: bool = True) -> str:
    """插入一份文档和它的块（一块一行），块 ID 带着文件哈希前缀，与解析器的做法一致。"""
    digest = hashlib.sha256(f"{name}\x1f{json.dumps(list(texts), ensure_ascii=False)}".encode("utf-8")).hexdigest()
    identifier = str(uuid.uuid4())
    model = DocumentModel(
        filename=f"{name}.txt", document_hash=digest, pages=[Page(1)],
        blocks=[Block(f"{digest[:8]}-p1-b{index:04d}", index, 1, (kinds or ["paragraph"] * len(texts))[index - 1], text) for index, text in enumerate(texts, start=1)],
    )
    with transaction() as conn:
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model, parser_version, block_count, ocr_page_count)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            # stored_path 指向库目录下一个不存在的文件：删除文档的接口会对它调用 unlink(missing_ok=True)
            (identifier, f"{name}.txt", ".txt", 1, digest, "ready", 1, 0, now(), "[]", str(database_path().parent / "uploads" / f"{identifier}.txt"), "", PARSER, len(model.blocks), 0),
        )
        if with_blocks:
            _store_blocks(conn, identifier, model)
    return identifier


def insert_job(document_id: str, status: str = "queued", *, mode: str = "hybrid", cancel_requested: int = 0, **columns) -> str:
    """不经 create_job，直接写一行任务：用来造各种状态的遗留任务。"""
    job_id = str(uuid.uuid4())
    values = {
        "id": job_id, "job_type": "extraction", "document_id": document_id, "mode": mode, "status": status,
        "attempt": 0 if status == "queued" else 1, "cancel_requested": cancel_requested, "input_hash": "0" * 64, "created_at": now(), **columns,
    }
    with transaction() as conn:
        conn.execute(f"INSERT INTO analysis_jobs({', '.join(values)}) VALUES({', '.join('?' * len(values))})", list(values.values()))
    return job_id


def rows(sql: str, params=()) -> list[dict]:
    with connect() as conn:
        return [dict(row) for row in conn.execute(sql, params)]


def audits(action: str) -> list[dict]:
    return [json.loads(row["detail"]) for row in rows("SELECT detail FROM audit_events WHERE action = ? ORDER BY id", (action,))]


def business_counts(document_id: str) -> dict[str, int]:
    """四张业务表里属于这份文档的行数，外加向量。block_verdicts 只带运行 id，按运行归属到文档。"""
    return {
        **{table: rows(f"SELECT COUNT(*) AS n FROM {table} WHERE document_id = ?", (document_id,))[0]["n"] for table in BUSINESS_TABLES if table != "block_verdicts"},
        "block_verdicts": rows("SELECT COUNT(*) AS n FROM block_verdicts WHERE run_id IN (SELECT id FROM extraction_runs WHERE document_id = ?)", (document_id,))[0]["n"],
        "embeddings": rows("SELECT COUNT(*) AS n FROM embeddings WHERE requirement_id IN (SELECT id FROM requirements WHERE document_id = ?)", (document_id,))[0]["n"],
    }


def requirements_of(document_id: str) -> list[dict]:
    with connect() as conn:
        return [item for item in list_requirements(conn) if item["document_id"] == document_id]


def use_model(monkeypatch, fake: FakeLLM) -> None:
    monkeypatch.setattr(jobs_module, "get_llm", lambda: fake)


def blocked_model(monkeypatch, script=api_script) -> tuple[FakeLLM, threading.Event]:
    """模型每次调用都先等 gate：测试在它卡住时请求取消、启动恢复或删除文档，然后放行。"""
    gate = threading.Event()
    fake = FakeLLM(script, gate=gate)
    use_model(monkeypatch, fake)
    return fake, gate


@contextmanager
def run_in_background(job_id: str, *gates: threading.Event):
    """在后台线程里跑任务。退出时放行模型并等线程结束，不让它带着这个用例的替换跑进后面的用例。"""
    outcome: dict = {}

    def target() -> None:
        try:
            outcome["returned"] = jobs.run_job(job_id)
        except BaseException as exc:  # noqa: BLE001 - 记下来交给用例断言
            outcome["raised"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    try:
        yield outcome
    finally:
        for gate in gates:
            gate.set()
        thread.join(20)
    assert not thread.is_alive(), "任务线程没有结束"


def embedding_hook(monkeypatch, hook) -> None:
    """向量计算时顺带执行 hook：提交事务之前（任务处于 validating）插入取消、启动恢复或故障。"""
    real = LocalHashEmbedding.embed

    def embed(self, texts):
        hook()
        return real(self, texts)

    monkeypatch.setattr(LocalHashEmbedding, "embed", embed)


def error_logs(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == "uvicorn.error" and record.levelno >= logging.ERROR]


def impatient_database(monkeypatch, timeout: float = 0.1) -> None:
    """把写锁的忙等超时从默认的 15 秒缩短：锁是真的，只是撞上之后不用等那么久。"""
    real_connect = db_module.connect

    def connect(path=None):
        conn = real_connect(path)
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        return conn

    monkeypatch.setattr(db_module, "connect", connect)  # transaction() 每次都经 server.db.connect 新开连接


@contextmanager
def write_lock():
    """另一个写者占住数据库的写锁（例如开着数据库工具在编辑）。退出时连接关闭，没有提交的事务随之回滚，锁放开。"""
    holder = sqlite3.connect(database_path(), isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        yield holder
    finally:
        holder.close()


def start_one_worker(monkeypatch) -> Callable[[], None]:
    """真实的一条工作线程（隔离夹具默认是 0），轮询和暂缓都用很短的时间。"""
    monkeypatch.setenv(jobs.WORKERS_VARIABLE, "1")
    monkeypatch.setattr(jobs_module, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(jobs_module, "DEFER_SECONDS", 0.3)
    return jobs.start_workers()


class Workspace:
    def create(self, document_id: str, mode: str = "hybrid", **options) -> dict:
        job, created = jobs.create_job(document_id, mode, **options)
        assert created
        return job

    def job(self, job_id: str) -> dict:
        job = jobs.get_job(job_id)
        assert job is not None, "任务不存在"
        return job

    def state(self, job_id: str) -> tuple[str, str | None]:
        job = self.job(job_id)
        return job["status"], job["stage"]

    def calls(self, job_id: str) -> list[dict]:
        return rows("SELECT * FROM analysis_runs WHERE job_id = ? ORDER BY rowid", (job_id,))


@pytest.fixture()
def workspace(tmp_path, monkeypatch) -> Workspace:
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "jobs.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    init_database()
    return Workspace()


@pytest.fixture()
def client(workspace):
    with TestClient(app) as test_client:
        yield test_client


# ---------- 状态机 ----------


@pytest.mark.parametrize("expected, to", [(before, after) for before in jobs.STATUSES for after in jobs.STATUSES])
def test_state_machine_allows_exactly_the_eleven_transitions(workspace, expected, to):
    job_id = insert_job(add_document(), expected)
    before_row = rows("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,))
    if (expected, to) in jobs.TRANSITIONS:
        jobs.transition(job_id, expected, to)
        assert workspace.state(job_id) == (to, {"running": "extracting", "validating": "validating"}.get(to))
    else:
        with pytest.raises(RuntimeError, match=f"非法的状态转换：{expected} → {to}"):
            jobs.transition(job_id, expected, to)  # 其余 38 种组合都是程序错误：在碰数据库之前就抛
        assert rows("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,)) == before_row  # 任务行不变


def test_the_transition_table_has_eleven_pairs_over_seven_statuses():
    assert len(jobs.TRANSITIONS) == 11 and set(jobs.STATUSES) == {"queued", "running", "validating", "needs_review", "failed", "cancelled", "interrupted"}
    assert set(jobs.ACTIVE) == {"queued", "running", "validating"} and set(jobs.TERMINAL) == {"needs_review", "failed", "cancelled", "interrupted"}


def test_transition_refuses_columns_that_are_not_part_of_a_state_change(workspace):
    job_id = insert_job(add_document(), "running")
    before_row = rows("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,))
    with pytest.raises(RuntimeError, match="不能写的列"):
        jobs.transition(job_id, "running", "validating", attempt=99)  # attempt 只由认领维护
    assert rows("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,)) == before_row


@pytest.mark.parametrize("mode", ["rules", "hybrid"])
def test_job_walks_queued_running_validating_and_ends_in_needs_review(workspace, monkeypatch, mode):
    document_id = add_document()
    fake = FakeLLM(api_script)
    use_model(monkeypatch, fake)
    job = workspace.create(document_id, mode)
    job_id = job["id"]
    assert (job["status"], job["stage"], job["attempt"], job["elapsed_ms"], job["cancel_requested"]) == ("queued", None, 0, 0, False)
    assert job["units_total"] == (1 if mode != "rules" else 0) and fake.calls == []  # 排队时就规划好了单元数；规划不调用模型
    seen: list[tuple[str, str | None]] = []
    real_transition, real_embed = jobs_module.transition, LocalHashEmbedding.embed

    def transition(job_id, expected, to, **fields):
        seen.append(workspace.state(job_id))  # 状态转换之前任务所处的状态和阶段
        return real_transition(job_id, expected, to, **fields)

    def embed(self, texts):
        seen.append(workspace.state(job_id))  # 算向量的时候：校验并写入
        return real_embed(self, texts)

    monkeypatch.setattr(jobs_module, "transition", transition)
    monkeypatch.setattr(LocalHashEmbedding, "embed", embed)
    assert jobs.run_job(job_id) is True
    done = workspace.job(job_id)
    assert seen == [("running", "extracting"), ("validating", "validating")]  # 规则任务没有模型调用阶段，但同样从 running 走到 validating
    assert (done["status"], done["stage"], done["attempt"]) == ("needs_review", None, 1)
    assert done["started_at"] and done["finished_at"] and done["run_id"] and done["error"] is None and done["error_code"] is None
    assert done["elapsed_ms"] >= 0
    assert jobs.run_job(job_id) is False and len(fake.calls) == (0 if mode == "rules" else 1)  # 已结束的任务不会再被认领


def test_claiming_the_same_queued_job_twice_succeeds_only_once(workspace):
    job_id = insert_job(add_document())
    assert jobs.claim_job(job_id) is True
    claimed = workspace.job(job_id)
    assert (claimed["status"], claimed["stage"], claimed["attempt"]) == ("running", "extracting", 1) and claimed["started_at"]
    assert jobs.claim_job(job_id) is False  # 第二个进程或线程来认领：影响行数是 0
    assert workspace.job(job_id)["attempt"] == 1
    assert jobs.claim_job(str(uuid.uuid4())) is False


# ---------- 取消 ----------


def test_cancelling_a_queued_job_cancels_it_at_once_and_it_is_never_run(client):
    document_id = add_document()
    job_id = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "rules"}).json()["id"]
    cancelled = client.post(f"/api/analysis/jobs/{job_id}/cancel")
    assert cancelled.status_code == 200 and set(cancelled.json()) == JOB_KEYS
    assert (cancelled.json()["status"], cancelled.json()["cancel_requested"], cancelled.json()["stage"], cancelled.json()["error_code"]) == ("cancelled", True, None, None)
    assert cancelled.json()["finished_at"] is not None
    assert jobs.run_job(job_id) is False  # 工作线程不会再运行它
    assert business_counts(document_id) == NOTHING
    assert audits("analysis_job_cancelled")[-1] == {"job_id": job_id, "job_type": "extraction", "units_done": 0, "units_total": 0, "llm_calls": 0}


def test_cancel_during_a_blocked_call_keeps_the_returned_unit_and_stops(client, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")  # 三个块各成一个单元
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch)
    job_id = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"}).json()["id"]
    assert jobs.get_job(job_id)["units_total"] == 3
    with run_in_background(job_id, gate):
        wait_until(lambda: len(fake.calls) == 1)
        running = client.get(f"/api/analysis/jobs/{job_id}").json()
        assert (running["status"], running["stage"], running["attempt"], running["elapsed_ms"] >= 0) == ("running", "extracting", 1, True)
        asked = client.post(f"/api/analysis/jobs/{job_id}/cancel")
        assert asked.status_code == 200 and (asked.json()["cancel_requested"], asked.json()["status"]) == (True, "running")  # 进行中的任务只置标记
        gate.set()
    done = client.get(f"/api/analysis/jobs/{job_id}").json()
    assert (done["status"], done["cancel_requested"], done["stage"]) == ("cancelled", True, None)
    assert len(fake.calls) == 1  # 第二个单元没有被调用
    assert [(row["unit_index"], row["validation_status"]) for row in rows("SELECT * FROM analysis_runs WHERE job_id = ?", (job_id,))] == [(0, "ok")]  # 取消之前已经返回的调用结果照实记录
    assert business_counts(document_id) == NOTHING
    assert audits("analysis_job_cancelled")[-1] == {"job_id": job_id, "job_type": "extraction", "units_done": 1, "units_total": 3, "llm_calls": 1}
    assert audits("analysis_job_failed") == []


def test_cancelling_a_finished_job_is_refused_and_cancelling_twice_is_idempotent(client):
    document_id = add_document()
    finished = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "rules"}).json()["id"]
    jobs.run_job(finished)
    refused = client.post(f"/api/analysis/jobs/{finished}/cancel")
    assert refused.status_code == 409 and refused.json()["detail"] == "任务已结束，无法取消"
    queued = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "rules"}).json()["id"]
    assert client.post(f"/api/analysis/jobs/{queued}/cancel").status_code == 200
    again = client.post(f"/api/analysis/jobs/{queued}/cancel")
    assert again.status_code == 200 and again.json()["status"] == "cancelled"
    missing = client.post(f"/api/analysis/jobs/{uuid.uuid4()}/cancel")
    assert missing.status_code == 404 and missing.json()["detail"] == "分析任务不存在"
    assert client.get(f"/api/analysis/jobs/{uuid.uuid4()}").status_code == 404


def test_cancel_requested_before_the_commit_rolls_the_whole_transaction_back(workspace, monkeypatch):
    document_id = add_document()
    use_model(monkeypatch, FakeLLM(api_script))
    job_id = workspace.create(document_id, "hybrid")["id"]
    embedding_hook(monkeypatch, lambda: jobs.request_cancel(job_id))  # 模型调用都已返回，向量计算的中途请求取消
    assert jobs.run_job(job_id) is True
    job = workspace.job(job_id)
    assert (job["status"], job["cancel_requested"], job["run_id"], job["result"], job["stage"]) == ("cancelled", True, None, None, None)
    assert business_counts(document_id) == NOTHING  # 提交事务整体回滚：没有任何业务数据
    assert len(workspace.calls(job_id)) == 1  # 已经返回的调用记录保留
    assert audits("analysis_job_cancelled")[-1]["job_id"] == job_id and audits("extraction_run") == []


def test_a_cancelled_job_ends_cancelled_even_if_the_call_in_flight_fails(client, monkeypatch):
    """请求取消时在途的那次调用失败：收尾之前的最后一次检查点看到取消，按取消收尾。是用户取消了任务，这次取消要留在审计里。"""
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch, failing_script)
    job_id = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"}).json()["id"]
    with run_in_background(job_id, gate):
        wait_until(lambda: len(fake.calls) == 1)
        asked = client.post(f"/api/analysis/jobs/{job_id}/cancel")
        assert asked.status_code == 200 and asked.json()["cancel_requested"] is True
        gate.set()  # 在途的调用这时返回：失败
    done = client.get(f"/api/analysis/jobs/{job_id}").json()
    assert (done["status"], done["cancel_requested"], done["error_code"], done["error"], done["run_id"], done["stage"]) == ("cancelled", True, None, None, None, None)
    assert len(fake.calls) == 1  # 取消之后没有再提交第二个单元
    assert [(row["unit_index"], row["validation_status"], row["error"]) for row in rows("SELECT * FROM analysis_runs WHERE job_id = ?", (job_id,))] == [(0, "error", "模型服务返回 503")]  # 失败的那次调用照实记录
    assert business_counts(document_id) == NOTHING
    assert [item for item in audits("analysis_job_cancelled") if item["job_id"] == job_id] == [{"job_id": job_id, "job_type": "extraction", "units_done": 1, "units_total": 3, "llm_calls": 1}]
    assert [item for item in audits("analysis_job_failed") if item["job_id"] == job_id] == []
    assert client.post(f"/api/analysis/jobs/{job_id}/cancel").json()["status"] == "cancelled"  # 已取消的任务再取消是幂等的


def test_a_cancel_requested_while_calls_are_in_flight_ends_cancelled_whatever_they_return(client, monkeypatch):
    """三个单元都已在途（之后没有提交之前的检查点）时请求取消，随后全部失败：收尾之前的最后一次检查点看到取消，按取消收尾。"""
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    monkeypatch.setenv(jobs.CONCURRENCY_VARIABLE, "3")
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch, failing_script)
    job_id = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"}).json()["id"]
    with run_in_background(job_id, gate):
        wait_until(lambda: len(fake.calls) == 3)
        assert client.post(f"/api/analysis/jobs/{job_id}/cancel").status_code == 200
        gate.set()
    done = client.get(f"/api/analysis/jobs/{job_id}").json()
    assert (done["status"], done["cancel_requested"], done["error_code"], done["error"]) == ("cancelled", True, None, None)
    assert [item for item in audits("analysis_job_cancelled") if item["job_id"] == job_id] == [{"job_id": job_id, "job_type": "extraction", "units_done": 3, "units_total": 3, "llm_calls": 3}]
    assert [item for item in audits("analysis_job_failed") if item["job_id"] == job_id] == [] and business_counts(document_id) == NOTHING


def test_a_cancel_seen_at_a_checkpoint_wins_over_a_call_that_fails_afterwards(workspace, monkeypatch):
    """提交之前的检查点已经看到取消，之后还在途的调用失败了：等它返回、照实记录，任务仍按取消收尾，不改成失败。"""
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    monkeypatch.setenv(jobs.CONCURRENCY_VARIABLE, "2")
    document_id = add_document()
    first_release, second_release = threading.Event(), threading.Event()

    def script(user: str) -> dict:
        if any(info["text"].startswith("投标人应提供型式试验报告") for info in unit_blocks(user).values()):
            first_release.wait()  # 第一个单元：等测试放行后正常返回
            return api_script(user)
        second_release.wait()  # 第二个单元：等得更久，然后失败
        return failing_script(user)

    fake = FakeLLM(script)
    use_model(monkeypatch, fake)
    job_id = workspace.create(document_id, "hybrid")["id"]
    with run_in_background(job_id, first_release, second_release):
        wait_until(lambda: len(fake.calls) == 2)  # 第一个、第二个单元都已在途
        jobs.request_cancel(job_id)
        first_release.set()  # 第一个单元返回并落库；紧接着的检查点看到取消
        wait_until(lambda: workspace.job(job_id)["units_done"] == 1)
        second_release.set()  # 第二个单元这时才失败
    job = workspace.job(job_id)
    assert (job["status"], job["cancel_requested"], job["error_code"], job["error"], job["run_id"]) == ("cancelled", True, None, None, None)
    assert len(fake.calls) == 2  # 第三个单元没有提交
    assert [(row["unit_index"], row["validation_status"]) for row in workspace.calls(job_id)] == [(0, "ok"), (1, "error")]  # 两次调用都照实记录
    assert business_counts(document_id) == NOTHING
    assert audits("analysis_job_cancelled")[-1] == {"job_id": job_id, "job_type": "extraction", "units_done": 2, "units_total": 3, "llm_calls": 2}
    assert [item for item in audits("analysis_job_failed") if item["job_id"] == job_id] == []


def test_a_job_taken_over_just_before_the_final_checkpoint_stops_without_converting(workspace, monkeypatch, caplog):
    """收尾之前的最后一次检查点同样按判定表办事：任务这时被别的实例标走了，就既不转成取消，也不转成失败。"""
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    document_id = add_document()
    failed_calls: list[str] = []

    def failing(user: str) -> dict:
        failed_calls.append(user)
        return failing_script(user)

    use_model(monkeypatch, FakeLLM(failing))
    job_id = workspace.create(document_id, "hybrid")["id"]
    real_checkpoint = jobs_module.checkpoint

    def checkpoint(inner_job_id: str, expected: str) -> str:
        if failed_calls:  # 在途的调用已经失败，这是收尾之前的那次检查点：另一个后端进程恰好这时启动
            jobs.recover_interrupted_jobs()
        return real_checkpoint(inner_job_id, expected)

    monkeypatch.setattr(jobs_module, "checkpoint", checkpoint)
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        assert jobs.run_job(job_id) is True  # 不抛错
    job = workspace.job(job_id)
    assert (job["status"], job["error_code"], job["run_id"], job["cancel_requested"], job["stage"]) == ("interrupted", "service_restarted", None, False, None)
    assert business_counts(document_id) == NOTHING and audits("analysis_job_failed") == [] and audits("analysis_job_cancelled") == []
    assert [record.getMessage() for record in caplog.records if record.name == "uvicorn.error"] == [f"任务 {job_id} 已被别的实例结束或移走，本实例停止处理它"]


# ---------- 被别的实例标走、启动恢复 ----------


def test_job_marked_interrupted_by_another_instance_stops_at_the_next_checkpoint(workspace, monkeypatch, caplog):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch)
    job_id = workspace.create(document_id, "hybrid")["id"]
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"), run_in_background(job_id, gate) as outcome:
        wait_until(lambda: len(fake.calls) == 1)
        assert jobs.recover_interrupted_jobs() == [job_id]  # 模拟另一个后端进程启动
        gate.set()
    assert outcome == {"returned": True}  # run_job 正常返回，不抛错
    job = workspace.job(job_id)
    assert (job["status"], job["stage"], job["error_code"], job["error"]) == ("interrupted", None, "service_restarted", jobs.RESTARTED_MESSAGE)
    assert len(fake.calls) == 1  # 被标走之后没有再提交新单元
    assert workspace.calls(job_id) == []  # 被标走之后返回的那次调用一行都不写
    assert business_counts(document_id) == NOTHING
    assert audits("analysis_job_failed") == [] and audits("analysis_job_cancelled") == []
    assert audits("analysis_job_interrupted") == [{"job_id": job_id, "reason": "service_restarted"}]
    assert [record.getMessage() for record in caplog.records if record.name == "uvicorn.error"] == [f"任务 {job_id} 已被别的实例结束或移走，本实例停止处理它"]


def test_job_marked_interrupted_before_the_commit_rolls_back_and_quietly_stops(workspace, monkeypatch):
    document_id = add_document()
    use_model(monkeypatch, FakeLLM(api_script))
    job_id = workspace.create(document_id, "hybrid")["id"]
    embedding_hook(monkeypatch, lambda: jobs.recover_interrupted_jobs())  # 模型调用都已返回，提交之前被另一个实例标走
    assert jobs.run_job(job_id) is True  # 不抛错
    job = workspace.job(job_id)
    assert (job["status"], job["run_id"], job["result"], job["error_code"], job["stage"]) == ("interrupted", None, None, "service_restarted", None)
    assert business_counts(document_id) == NOTHING  # 提交事务整体回滚
    assert len(workspace.calls(job_id)) == 1
    assert audits("analysis_job_failed") == [] and audits("analysis_job_cancelled") == [] and audits("extraction_run") == []


def test_failure_after_the_job_was_taken_over_neither_converts_nor_audits(workspace, monkeypatch, caplog):
    document_id = add_document()
    use_model(monkeypatch, FakeLLM(api_script))
    job_id = workspace.create(document_id, "hybrid")["id"]

    def take_over_then_fail():
        jobs.recover_interrupted_jobs()
        raise httpx.HTTPError("Embedding 服务返回 503")

    embedding_hook(monkeypatch, take_over_then_fail)
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        assert jobs.run_job(job_id) is True  # 不抛错：收尾只是条件更新，影响 0 行
    job = workspace.job(job_id)
    assert (job["status"], job["error_code"], job["error"]) == ("interrupted", "service_restarted", jobs.RESTARTED_MESSAGE)
    assert business_counts(document_id) == NOTHING
    assert audits("analysis_job_failed") == []
    assert [record.getMessage() for record in caplog.records if record.name == "uvicorn.error"] == [f"任务 {job_id} 没有记为失败（embedding_unavailable）：它已不存在，或已被别的实例结束"]


def test_cancelling_then_taking_over_leaves_the_job_interrupted(workspace, monkeypatch):
    """取消收尾是条件更新：已请求取消但随后被别的实例标成 interrupted 的任务保持 interrupted。"""
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch)
    job_id = workspace.create(document_id, "hybrid")["id"]
    with run_in_background(job_id, gate):
        wait_until(lambda: len(fake.calls) == 1)
        jobs.request_cancel(job_id)
        jobs.recover_interrupted_jobs()
        gate.set()
    job = workspace.job(job_id)
    assert (job["status"], job["cancel_requested"], job["error_code"]) == ("interrupted", True, "service_restarted")
    assert workspace.calls(job_id) == [] and len(fake.calls) == 1
    assert audits("analysis_job_cancelled") == []
    jobs.settle_stopped(job_id, "cancelled")  # 直接调用收尾也不会把它改成 cancelled
    jobs.settle_stopped(job_id, "missing")
    assert workspace.job(job_id)["status"] == "interrupted" and audits("analysis_job_cancelled") == []


def test_startup_marks_leftover_jobs_interrupted_and_leaves_finished_ones_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "restart.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    init_database()
    document_id = add_document()
    leftover = {status: insert_job(document_id, status, started_at=now()) for status in ("running", "validating")}
    leftover["queued"] = insert_job(document_id, "queued")
    finished_id = insert_job(document_id, "needs_review", run_id="earlier-run", finished_at=now())
    finished_row = rows("SELECT * FROM analysis_jobs WHERE id = ?", (finished_id,))
    with TestClient(app) as client:  # 启动：先恢复遗留任务，然后才启动工作线程
        for status, job_id in leftover.items():
            job = client.get(f"/api/analysis/jobs/{job_id}").json()
            assert (job["status"], job["error_code"], job["error"], job["stage"]) == ("interrupted", "service_restarted", jobs.RESTARTED_MESSAGE, None)
            assert job["finished_at"] is not None and job["elapsed_ms"] >= 0
        kept = client.get(f"/api/analysis/jobs/{finished_id}").json()
        assert (kept["status"], kept["run_id"], kept["error_code"], kept["error"]) == ("needs_review", "earlier-run", None, None)
        assert jobs.run_job(leftover["queued"]) is False  # 已中断的排队任务不会再被认领
    assert sorted(item["job_id"] for item in audits("analysis_job_interrupted")) == sorted(leftover.values())
    assert rows("SELECT * FROM analysis_jobs WHERE id = ?", (finished_id,)) == finished_row  # 已完成的任务一行都没动
    assert jobs.recover_interrupted_jobs() == []  # 没有遗留任务时什么都不写


def test_retrying_an_interrupted_job_creates_a_new_job_and_leaves_the_old_one_alone(client, monkeypatch):
    use_model(monkeypatch, FakeLLM(api_script))
    document_id = add_document()
    stale = insert_job(document_id, "interrupted", started_at=now(), finished_at=now(), error_code="service_restarted", error=jobs.RESTARTED_MESSAGE)
    stale_row = rows("SELECT * FROM analysis_jobs WHERE id = ?", (stale,))
    created = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid", "retry_of_job_id": stale})
    assert created.status_code == 201 and set(created.json()) == JOB_KEYS
    job = created.json()
    assert job["id"] != stale and (job["status"], job["retry_of_job_id"], job["mode"]) == ("queued", stale, "hybrid")
    jobs.run_job(job["id"])
    assert client.get(f"/api/analysis/jobs/{job['id']}").json()["status"] == "needs_review"
    assert rows("SELECT * FROM analysis_jobs WHERE id = ?", (stale,)) == stale_row


# ---------- 重复提交与重试 ----------


def test_submitting_the_same_job_while_it_is_active_returns_200_and_the_same_id(client, monkeypatch):
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch)
    payload = {"document_id": document_id, "mode": "hybrid"}
    first = client.post("/api/analysis/jobs", json=payload)
    assert first.status_code == 201 and first.json()["status"] == "queued"
    queued = client.post("/api/analysis/jobs", json=payload)
    assert queued.status_code == 200 and queued.json()["id"] == first.json()["id"]  # 排队中：没有新建
    with run_in_background(first.json()["id"], gate):
        wait_until(lambda: len(fake.calls) == 1)
        running = client.post("/api/analysis/jobs", json=payload)
        assert running.status_code == 200 and (running.json()["id"], running.json()["status"]) == (first.json()["id"], "running")  # 进行中同理
        gate.set()
    assert len(rows("SELECT id FROM analysis_jobs WHERE document_id = ?", (document_id,))) == 1  # 表里只有一行
    other_mode = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "rules"})
    assert other_mode.status_code == 201  # 不同模式不算同一个任务


def test_a_job_that_was_asked_to_cancel_no_longer_counts_as_active_and_finished_ones_do_not_block(client):
    document_id = add_document()
    payload = {"document_id": document_id, "mode": "rules"}
    first = client.post("/api/analysis/jobs", json=payload)
    assert first.status_code == 201
    client.post(f"/api/analysis/jobs/{first.json()['id']}/cancel")  # 排队中：立即取消
    second = client.post("/api/analysis/jobs", json=payload)
    assert second.status_code == 201 and second.json()["id"] != first.json()["id"]  # 已请求取消的任务不再算进行中
    jobs.run_job(second.json()["id"])
    third = client.post("/api/analysis/jobs", json=payload)
    assert third.status_code == 201 and third.json()["id"] not in {first.json()["id"], second.json()["id"]}  # 任务结束后可以再建
    missing = client.post("/api/analysis/jobs", json={"document_id": str(uuid.uuid4()), "mode": "rules"})
    assert missing.status_code == 404 and missing.json()["detail"] == "文档不存在"


def test_retry_of_must_be_a_finished_job_of_the_same_document(client, monkeypatch):
    use_model(monkeypatch, FakeLLM(api_script))
    document_id, other = add_document("甲"), add_document("乙")
    active = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"}).json()["id"]
    elsewhere = client.post("/api/analysis/jobs", json={"document_id": other, "mode": "hybrid"}).json()["id"]
    jobs.run_job(elsewhere)
    before = len(rows("SELECT id FROM analysis_jobs"))
    for retry_of in (active, elsewhere, str(uuid.uuid4())):  # 进行中的任务、别的文档的任务、不存在的任务
        refused = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid", "retry_of_job_id": retry_of})
        assert refused.status_code == 422 and refused.json()["detail"] == "retry_of_job_id 必须指向同一文档上已结束的抽取任务"
    assert len(rows("SELECT id FROM analysis_jobs")) == before


def test_only_an_explicit_rules_job_yields_rule_candidates_after_a_failure(client, monkeypatch):
    use_model(monkeypatch, FakeLLM(failing_script))
    document_id = add_document()
    failed = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"}).json()["id"]
    jobs.run_job(failed)
    assert client.get(f"/api/analysis/jobs/{failed}").json()["status"] == "failed"
    retry = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid", "retry_of_job_id": failed})
    assert retry.status_code == 201 and retry.json()["retry_of_job_id"] == failed
    jobs.run_job(retry.json()["id"])
    retried = client.get(f"/api/analysis/jobs/{retry.json()['id']}").json()
    assert (retried["status"], retried["error_code"], retried["mode"]) == ("failed", "llm_call_failed", "hybrid")  # 同模式重试仍然失败
    assert requirements_of(document_id) == []  # 得不到规则候选
    fallback = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "rules", "retry_of_job_id": failed})
    assert fallback.status_code == 201
    chosen = fallback.json()
    assert (chosen["mode"], chosen["retry_of_job_id"], chosen["model"]) == ("rules", failed, None)
    assert audits("analysis_job_created")[-1] == {
        "job_id": chosen["id"], "job_type": "extraction", "mode": "rules", "document_id": document_id, "requirement_id": None, "retry_of_job_id": failed, "model": None,
    }  # 这次退回规则通道是用户的显式选择，记录在任务和审计里
    jobs.run_job(chosen["id"])
    assert client.get(f"/api/analysis/jobs/{chosen['id']}").json()["status"] == "needs_review"
    candidates = requirements_of(document_id)
    assert sorted(item["original_text"] for item in candidates) == sorted(["投标人应提供型式试验报告。", "卖方应提供备品备件清单。", "质保期不得低于 24 个月。"])
    assert all(item["source"] == "rules" and item["needs_review"] is False for item in candidates)


# ---------- 预算 ----------


def test_call_budget_is_checked_before_any_model_call(workspace, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")  # 三个块各成一个单元
    monkeypatch.setenv(jobs.MAX_CALLS_VARIABLE, "1")
    document_id = add_document()
    fake = FakeLLM(api_script)
    use_model(monkeypatch, fake)
    job_id = workspace.create(document_id, "hybrid")["id"]
    assert workspace.job(job_id)["units_total"] == 3  # 创建时照常规划；上限在运行之前的预检里查
    assert jobs.run_job(job_id) is True
    job = workspace.job(job_id)
    assert job["error_code"] == "call_budget_exceeded"
    assert job["error"] == f"文档共 3 个单元，超过单个任务的调用上限 1（{jobs.MAX_CALLS_VARIABLE}），未调用模型。请调大上限后重试。"
    assert (job["status"], job["llm_calls"], job["prompt_tokens"], job["run_id"]) == ("failed", 0, 0, None)
    assert fake.calls == [] and workspace.calls(job_id) == [] and business_counts(document_id) == NOTHING


def test_input_token_budget_stops_before_the_next_unit(workspace, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    monkeypatch.setenv(jobs.MAX_INPUT_TOKENS_VARIABLE, "200")  # 假模型每次调用报告 120 个输入 token
    document_id = add_document()
    fake = FakeLLM(api_script)
    use_model(monkeypatch, fake)
    job_id = workspace.create(document_id, "hybrid")["id"]
    jobs.run_job(job_id)
    job = workspace.job(job_id)
    assert job["error_code"] == "input_budget_exceeded"
    assert job["error"] == f"累计输入 token 已达上限 200（{jobs.MAX_INPUT_TOKENS_VARIABLE}），在第 3 个单元之前停止，未继续调用模型。"
    assert len(fake.calls) == 2  # 两次调用返回后累计 240，达到上限：第三个单元没有调用
    assert [row["unit_index"] for row in workspace.calls(job_id)] == [0, 1]  # 已返回的调用都有记录
    assert (job["llm_calls"], job["units_done"], job["prompt_tokens"]) == (2, 2, 240)
    assert business_counts(document_id) == NOTHING


def test_time_budget_stops_before_the_next_unit_without_sleeping(workspace, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    monkeypatch.setenv(jobs.MAX_MINUTES_VARIABLE, "30")
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch)
    job_id = workspace.create(document_id, "hybrid")["id"]
    with run_in_background(job_id, gate):
        wait_until(lambda: len(fake.calls) == 1)
        with transaction() as conn:  # 第一个单元还在途：把任务的开始时间改到一小时以前
            conn.execute("UPDATE analysis_jobs SET started_at = ? WHERE id = ?", ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), job_id))
        gate.set()
    job = workspace.job(job_id)
    assert job["error_code"] == "time_budget_exceeded"
    assert job["error"] == f"任务总时长达上限 30 分钟（{jobs.MAX_MINUTES_VARIABLE}），在第 2 个单元之前停止，未继续调用模型。"
    assert len(fake.calls) == 1 and [row["unit_index"] for row in workspace.calls(job_id)] == [0]
    assert business_counts(document_id) == NOTHING


# ---------- 模型失败不改业务数据 ----------


def test_when_every_unit_fails_the_job_fails_and_nothing_falls_back_to_rules(client, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    monkeypatch.setenv(jobs.CONCURRENCY_VARIABLE, "3")  # 三个单元同时在途，全部失败
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch, failing_script)
    job_id = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"}).json()["id"]
    with run_in_background(job_id, gate):
        wait_until(lambda: len(fake.calls) == 3)
        gate.set()
    job = client.get(f"/api/analysis/jobs/{job_id}").json()
    assert (job["status"], job["mode"], job["error_code"], job["error"]) == ("failed", "hybrid", "llm_call_failed", "第 1 个单元调用失败：模型服务返回 503")  # 原因读得到
    assert (job["run_id"], job["result"], job["llm_calls"], job["stage"]) == (None, None, 3, None)
    assert business_counts(document_id) == NOTHING  # 没有退回规则通道：规则命中的句子也没有变成候选
    assert [row["validation_status"] for row in rows("SELECT * FROM analysis_runs WHERE job_id = ? ORDER BY rowid", (job_id,))] == ["error"] * 3


def test_one_failed_unit_fails_the_whole_job_and_keeps_what_the_others_returned(workspace, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")

    def partial(user: str) -> dict:
        if any(info["text"].startswith("质保期") for info in unit_blocks(user).values()):
            raise LLMError("连接模型服务失败：ReadTimeout", prompt_tokens=500, completion_tokens=800)
        return api_script(user)

    document_id = add_document()
    fake = FakeLLM(partial)
    use_model(monkeypatch, fake)
    job_id = workspace.create(document_id, "hybrid")["id"]
    jobs.run_job(job_id)
    job = workspace.job(job_id)
    assert (job["status"], job["error_code"], job["error"]) == ("failed", "llm_call_failed", "第 2 个单元调用失败：连接模型服务失败：ReadTimeout")
    assert len(fake.calls) == 2  # 失败之后没有再提交新单元：第三个单元没有被调用
    assert [(row["unit_index"], row["validation_status"], row["error"]) for row in workspace.calls(job_id)] == [(0, "ok", None), (1, "error", "连接模型服务失败：ReadTimeout")]
    assert (job["llm_calls"], job["units_done"], job["prompt_tokens"], job["completion_tokens"]) == (2, 2, 120 + 500, 60 + 800)  # 失败调用报告的用量照实累加
    assert business_counts(document_id) == NOTHING


def test_model_modes_need_a_model_and_rules_does_not(client):
    document_id = add_document()
    before, documents_before = len(rows("SELECT id FROM analysis_jobs")), len(client.get("/api/documents").json()["items"])
    for mode in ("llm", "hybrid"):
        refused = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": mode})
        assert refused.status_code == 409 and refused.json()["detail"] == UNCONFIGURED
    assert len(rows("SELECT id FROM analysis_jobs")) == before  # 没有任务行
    content = "测试技术协议\n设备应支持远程告警。\n供应商必须提供中文测试报告。\n".encode("utf-8")
    for data in ({"mode": "llm"}, {"mode": "hybrid"}, {}):  # 显式 llm、显式 hybrid、不传（默认 hybrid）
        blocked = client.post("/api/documents", files={"file": ("未配置.txt", content, "text/plain")}, data=data)
        assert blocked.status_code == 409 and blocked.json()["detail"] == UNCONFIGURED, data
    assert len(client.get("/api/documents").json()["items"]) == documents_before  # 文档没有入库
    assert client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "rules"}).status_code == 201  # 显式 rules 照常


# ---------- 输入哈希与调用记录 ----------


def test_every_unit_call_is_recorded_with_its_input_and_output(workspace, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")

    def script(user: str) -> dict:  # 除了通过校验的建议，再给一条引文不在原文里的：被门 A 拒收
        block_id = next(iter(unit_blocks(user)))
        return {"verdicts": verdicts_for(user), "requirements": [*api_script(user)["requirements"], requirement(block_id, "这句引文在原文里并不存在")]}

    document_id = add_document()
    fake = FakeLLM(script)
    use_model(monkeypatch, fake)
    job_id = workspace.create(document_id, "llm")["id"]
    jobs.run_job(job_id)
    recorded = workspace.calls(job_id)
    assert [row["unit_index"] for row in recorded] == [0, 1, 2] and len(fake.calls) == 3
    name = rows("SELECT name FROM documents WHERE id = ?", (document_id,))[0]["name"]
    units = llm_extraction.build_units(blocks_from_rows(rows("SELECT * FROM document_blocks WHERE document_id = ? ORDER BY idx", (document_id,))), 40, name)
    assert [list(unit.blocks) for unit in units] == [json.loads(row["block_ids_json"]) for row in recorded]
    for row, unit, sent in zip(recorded, units, fake.calls, strict=True):
        assert (row["job_id"], row["stage"], row["created_at"] is not None) == (job_id, "extraction", True)
        assert row["input_hash"] == unit_input_hash(unit, fake) and len(row["input_hash"]) == 64
        assert (row["provider"], row["model"], row["prompt_version"], row["taxonomy_version"], row["reasoning_effort"]) == ("fake", "fake-model", llm_extraction.PROMPT_VERSION, TAXONOMY_VERSION, None)
        assert row["output_text"] == json.dumps(script(sent), ensure_ascii=False)  # 等于模型 content 的原文
        assert (row["validation_status"], row["accepted"], row["rejected"], row["error"]) == ("ok", len(api_script(sent)["requirements"]), 1, None)
        assert (row["prompt_tokens"], row["completion_tokens"], row["elapsed_ms"]) == (120, 60, 5)
    job = workspace.job(job_id)
    assert (job["llm_calls"], job["units_done"], job["prompt_tokens"], job["completion_tokens"]) == (3, 3, 360, 180)


def test_call_records_carry_the_heading_and_a_carry_over_summary_but_never_the_text(workspace, monkeypatch):
    """任务路径下每个单元的调用记录带着上下文摘要：标题路径，以及拆分的块从上一个单元的末尾承接了多少字（只有块 ID 和字数，不存正文）。"""
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "120")
    document_id = add_document("承接上文", ["占位"], with_blocks=False)
    heading, paragraph = f"{document_id[:8]}-p001-b0001", f"{document_id[:8]}-p001-b0002"
    long_text = "".join(f"第{index}句设备应满足要求{index}。" for index in range(1, 13))  # 一个被拆到三个单元的长段落
    model = DocumentModel(filename="承接上文.txt", document_hash=document_id, pages=[Page(1)], blocks=[
        Block(heading, 1, 1, "heading", "3 试验", level=1), Block(paragraph, 2, 1, "paragraph", long_text),
    ])
    with transaction() as conn:
        _store_blocks(conn, document_id, model)
        conn.execute("UPDATE documents SET block_count = 2 WHERE id = ?", (document_id,))
    fake = FakeLLM(api_script)
    use_model(monkeypatch, fake)
    job_id = workspace.create(document_id, "llm")["id"]
    jobs.run_job(job_id)
    job = workspace.job(job_id)
    assert job["status"] == "needs_review"
    recorded = workspace.calls(job_id)
    assert job["units_total"] == len(recorded) == len(fake.calls) == 3
    assert fake.calls[0].startswith("【文档】承接上文.txt\n【标题上下文】3 试验\n\n【文档片段】\n")  # 任务路径带着文档的文件名
    assert "【承接上文】" not in fake.calls[0] and all("【承接上文】" in call for call in fake.calls[1:])
    contexts = [json.loads(row["context_json"]) for row in recorded]
    assert contexts[0] == {"heading": "3 试验", "carry_over": None}
    for previous, context in zip(fake.calls, contexts[1:]):
        tail = unit_blocks(previous)[paragraph]["text"].splitlines()[-1]  # 上一个单元里这个块的最后一段
        assert context == {"heading": "3 试验", "carry_over": {"block_id": paragraph, "chars": len(tail[-200:])}}
    assert [None if item["carry_over"] is None else item["carry_over"]["chars"] for item in contexts] == [None, 60, 48]
    assert "第1句" not in "".join(row["context_json"] for row in recorded)  # 只有块 ID 和字数，没有正


def test_job_input_hash_tracks_the_document_the_mode_and_the_prompt_version(workspace, monkeypatch):
    use_model(monkeypatch, FakeLLM(api_script))
    document_id = add_document("原稿")
    first = workspace.create(document_id, "hybrid")
    jobs.run_job(first["id"])
    assert len(first["input_hash"]) == 64
    assert workspace.create(document_id, "hybrid")["input_hash"] == first["input_hash"]  # 同样的输入：哈希相同
    edited = add_document("改过一个字", (*TEXTS[:2], "额定容量：240 MVA，允许偏差 ± 5 %"))
    assert workspace.create(edited, "hybrid")["input_hash"] != first["input_hash"]  # 文档文本变了
    assert workspace.create(document_id, "rules")["input_hash"] != first["input_hash"]  # 模式变了
    model_job = workspace.create(document_id, "llm")
    assert model_job["input_hash"] != first["input_hash"]  # 模式变了
    jobs.run_job(model_job["id"])  # 让它结束：同一文档、同一模式有进行中的任务时不会再新建
    monkeypatch.setattr(llm_extraction, "PROMPT_VERSION", "extract-v0-test")  # 用一个不会成为真实版本号的值
    assert workspace.create(document_id, "llm")["input_hash"] != model_job["input_hash"]  # 同一文档、同一模式，只有提示词版本变了


class _Reply:
    """模型服务的替身响应。"""

    text = ""

    def __init__(self, status: int, payload: dict) -> None:
        self.status_code, self._payload = status, payload

    def json(self) -> dict:
        return self._payload


def _answered_content(user: str) -> str:
    return json.dumps(api_script(user), ensure_ascii=False)


def test_reasoning_content_never_reaches_call_records_the_job_or_the_audit(client, monkeypatch):
    for key, value in CONFIG.items():
        monkeypatch.setenv(key, value)

    def answering(url, headers, json, timeout):  # 真实适配器发出的请求：响应里同时带着正文和思考内容
        assert url == "http://127.0.0.1:9/v1/chat/completions" and headers["Authorization"] == f"Bearer {KEY}"
        return _Reply(200, {"choices": [{"message": {"role": "assistant", "content": _answered_content(json["messages"][-1]["content"]), "reasoning_content": THINKING}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 11, "completion_tokens": 22}})

    monkeypatch.setattr(httpx, "post", answering)  # 只替换 HTTP：模型从配置里取，不替换 get_llm
    sent: list[str] = []
    real_answering = answering

    def recording(url, headers, json, timeout):
        sent.append(json["messages"][-1]["content"])
        return real_answering(url, headers, json, timeout)

    monkeypatch.setattr(httpx, "post", recording)
    document_id = add_document()
    created = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "llm"})
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    assert (created.json()["provider"], created.json()["model"], created.json()["prompt_version"], created.json()["reasoning_effort"]) == ("openai_compatible", "probe-chat", "extract-v2", "max")
    jobs.run_job(job_id)
    job = client.get(f"/api/analysis/jobs/{job_id}").json()
    assert (job["status"], job["prompt_tokens"], job["completion_tokens"], job["llm_calls"]) == ("needs_review", 11, 22, 1)
    with connect() as conn:
        outputs = [row["output_text"] for row in conn.execute("SELECT output_text FROM analysis_runs WHERE job_id = ?", (job_id,))]
        details = "".join(row["detail"] for row in conn.execute("SELECT detail FROM audit_events"))
    assert len(sent) == 1 and outputs == [_answered_content(sent[0])]  # 调用记录里只有模型输出的正文
    seen = "".join(outputs) + details + json.dumps(job, ensure_ascii=False) + client.get(f"/api/documents/{document_id}").text + client.get("/api/dashboard").text
    assert THINKING not in seen and "reasoning_content" not in seen and KEY not in seen


# ---------- 并发 ----------


def _slow_first(user: str) -> dict:
    block_id, info = next(iter(unit_blocks(user).items()))
    time.sleep(0.08 if "要求1。" in info["text"] else 0.01)  # 第一个单元最慢：后面的单元先返回
    return {"verdicts": verdicts_for(user), "requirements": [requirement(block_id, info["text"])]}


def _outcome(document_id: str, stats: dict) -> tuple:
    candidates = sorted((item["source"], item["original_text"], item["needs_review"]) for item in requirements_of(document_id))
    return candidates, {key: value for key, value in stats.items() if key != "elapsed_ms"}


def test_concurrent_calls_are_recorded_in_document_order_and_change_no_results(workspace, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")  # 五个块各成一个单元
    monkeypatch.setenv(jobs.CONCURRENCY_VARIABLE, "3")
    concurrent, serial = add_document("并发", FIVE), add_document("串行", FIVE)
    fake = FakeLLM(_slow_first, delay=0.01)
    use_model(monkeypatch, fake)
    job_id = workspace.create(concurrent, "hybrid")["id"]
    jobs.run_job(job_id)
    assert fake.max_active >= 2 and len(fake.calls) == 5  # 至少有两个调用同时进行
    assert [row["unit_index"] for row in workspace.calls(job_id)] == [0, 1, 2, 3, 4]  # 落库顺序是文档顺序，不是完成顺序
    job = workspace.job(job_id)
    assert (job["status"], job["units_done"], job["llm_calls"]) == ("needs_review", 5, 5)
    blocks = blocks_from_rows(rows("SELECT * FROM document_blocks WHERE document_id = ? ORDER BY idx", (concurrent,)))
    run = run_extraction(blocks, serial, "hybrid", FakeLLM(_slow_first, delay=0.01), PARSER)  # 同一份内容串行跑一遍
    with connect() as conn:
        stats = get_run(conn, job["run_id"])["stats"]
    assert _outcome(concurrent, stats) == _outcome(serial, run["stats"])
    assert stats["llm_accepted"] == 5 and not stats["llm_errors"]


# ---------- 写入 ----------


@pytest.mark.parametrize("mode", ["rules", "hybrid"])
def test_embedding_failure_fails_the_job_before_anything_is_written(workspace, monkeypatch, mode):
    document_id = add_document()
    use_model(monkeypatch, FakeLLM(api_script))
    job_id = workspace.create(document_id, mode)["id"]

    def unavailable():
        raise httpx.HTTPError("Embedding 服务返回 503")

    embedding_hook(monkeypatch, unavailable)
    jobs.run_job(job_id)
    job = workspace.job(job_id)
    assert (job["status"], job["error_code"], job["error"], job["run_id"]) == ("failed", "embedding_unavailable", "向量计算失败，未写入任何数据：HTTPError", None)
    assert business_counts(document_id) == NOTHING
    assert audits("analysis_job_failed")[-1] == {
        "job_id": job_id, "job_type": "extraction", "mode": mode, "error_code": "embedding_unavailable", "error": "向量计算失败，未写入任何数据：HTTPError",
        "units_done": 1 if mode != "rules" else 0, "units_total": 1 if mode != "rules" else 0, "llm_calls": 1 if mode != "rules" else 0,
    }


def test_a_failure_inside_the_commit_rolls_back_and_is_reported_as_internal_error(workspace, monkeypatch):
    document_id = add_document()
    use_model(monkeypatch, FakeLLM(api_script))
    job_id = workspace.create(document_id, "hybrid")["id"]

    def broken(text: str) -> str:
        raise RuntimeError("全文索引写入失败")

    monkeypatch.setattr(extraction_runs, "fts_content", broken)  # 运行记录和第一条需求已经写进事务里，到这里才出错
    jobs.run_job(job_id)
    job = workspace.job(job_id)
    assert (job["status"], job["error_code"], job["error"], job["run_id"], job["stage"]) == ("failed", "internal_error", "未预期的错误：RuntimeError: 全文索引写入失败", None, None)
    assert business_counts(document_id) == NOTHING  # 整体回滚：不是 needs_review，也没有任何业务数据
    failed = [item for item in audits("analysis_job_failed") if item["job_id"] == job_id]
    assert len(failed) == 1 and failed[0]["error_code"] == "internal_error" and audits("extraction_run") == []


@pytest.mark.parametrize("saved", [
    {"compliance_status": "met", "workflow_state": "approved", "owner": "评审员"},  # 批准
    {"compliance_status": "met", "owner": "评审员"},  # 只保存评审意见：状态仍是 pending，人工保存本身就意味着复核已经发生
], ids=["approved", "reviewed"])
def test_a_requirement_the_reviewer_touched_while_vectors_were_computed_is_not_flagged(client, monkeypatch, saved):
    """读完可打"需复核"标记的候选之后要算一次向量（可能是一次很慢的远程调用）：这期间评审员动过的需求，提交时不能再改。"""
    document_id = add_document()
    rules_job = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "rules"}).json()["id"]
    jobs.run_job(rules_job)
    target = next(item for item in requirements_of(document_id) if item["original_text"] == "卖方应提供备品备件清单。")
    assert target["needs_review"] is False and (target["workflow_state"], target["revision"]) == ("pending", 1)
    use_model(monkeypatch, FakeLLM(api_script))

    def review_during_embeddings() -> None:
        saved_result = client.patch(f"/api/requirements/{target['id']}", json=saved)
        assert saved_result.status_code == 200, saved_result.text

    embedding_hook(monkeypatch, review_during_embeddings)
    hybrid = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"}).json()["id"]
    assert jobs.run_job(hybrid) is True
    done = client.get(f"/api/analysis/jobs/{hybrid}").json()
    assert done["status"] == "needs_review"
    reviewed = client.get(f"/api/requirements/{target['id']}").json()["requirement"]
    assert (reviewed["workflow_state"], reviewed["compliance_status"], reviewed["owner"]) == (saved.get("workflow_state", "pending"), "met", "评审员")
    assert (reviewed["needs_review"], reviewed["review_reason"], reviewed["revision"]) == (False, None, target["revision"] + 1)  # 只有评审员那一次保存：重跑没有再动它
    stats = client.get(f"/api/runs/{done['run_id']}").json()["stats"]
    # 规则任务留下的三条里，"型式试验报告"被模型覆盖，另外两条是模型没抽到、又与已有需求重复的安全网命中：没被动过的那条照常打标记
    assert stats["needs_review_flagged_existing"] == 1 and stats["needs_review"] == 0
    assert audits("extraction_run")[-1]["needs_review"] == stats["needs_review"] + stats["needs_review_flagged_existing"] == 1
    other = next(item for item in requirements_of(document_id) if item["original_text"] == "质保期不得低于 24 个月。")
    assert other["needs_review"] is True and "LLM 未抽取" in other["review_reason"]


def test_deleting_the_document_while_the_job_runs_stops_it_without_a_trace(client, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch)
    job_id = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"}).json()["id"]
    with run_in_background(job_id, gate) as outcome:
        wait_until(lambda: len(fake.calls) == 1)
        assert client.delete(f"/api/documents/{document_id}").json()["deleted"] is True
        gate.set()
    assert outcome == {"returned": True}  # run_job 正常返回，不抛错
    assert len(fake.calls) == 1 and client.get(f"/api/analysis/jobs/{job_id}").status_code == 404  # 任务随文档级联删除
    assert audits("analysis_job_failed") == [] and audits("analysis_job_cancelled") == []
    for table in ("requirements", "requirement_suggestions", "extraction_runs", "document_blocks", "analysis_jobs"):
        assert rows(f"SELECT COUNT(*) AS n FROM {table} WHERE document_id = ?", (document_id,))[0]["n"] == 0, table
    assert rows("SELECT COUNT(*) AS n FROM analysis_runs WHERE job_id = ?", (job_id,))[0]["n"] == 0  # 没有指向已删除任务的数据


# ---------- 工作线程 ----------


def test_zero_workers_start_no_thread(monkeypatch):
    monkeypatch.setenv(jobs.WORKERS_VARIABLE, "0")
    jobs.start_workers()()
    assert worker_threads() == []


def test_real_worker_threads_run_queued_jobs_without_the_test_driving_them(tmp_path, monkeypatch):
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "workers.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv(jobs.WORKERS_VARIABLE, "1")
    monkeypatch.setattr(jobs_module, "POLL_SECONDS", 0.05)
    fake = FakeLLM(api_script)
    use_model(monkeypatch, fake)
    with TestClient(app) as client:  # 服务启动时拉起工作线程，关停时停掉
        job_id = client.post("/api/analysis/jobs", json={"document_id": add_document(), "mode": "hybrid"}).json()["id"]
        wait_until(lambda: jobs.get_job(job_id)["status"] in jobs.TERMINAL)  # 没有人调用 run_job：线程自己认领并跑完
        done = client.get(f"/api/analysis/jobs/{job_id}").json()
        assert (done["status"], done["attempt"], done["run_id"] is not None) == ("needs_review", 1, True) and len(fake.calls) == 1
    assert worker_threads() == []  # 停止函数结束了线程


def test_a_worker_moves_on_after_a_job_is_taken_over_mid_flight(workspace, monkeypatch):
    monkeypatch.setenv(jobs.WORKERS_VARIABLE, "1")  # 隔离夹具默认是 0：这里要真实的工作线程
    monkeypatch.setattr(jobs_module, "POLL_SECONDS", 0.05)
    fake, gate = blocked_model(monkeypatch)
    first = workspace.create(add_document("第一份"), "hybrid")
    second_document = add_document("第二份")
    stop = jobs.start_workers()
    try:
        wait_until(lambda: len(fake.calls) == 1)  # 工作线程已经认领第一个任务，模型卡在调用上
        assert workspace.state(first["id"]) == ("running", "extracting")
        assert jobs.recover_interrupted_jobs() == [first["id"]]  # 模拟另一个后端进程启动：第一个任务被标成已中断
        second = workspace.create(second_document, "rules")  # 线程接下来要处理的任务
        gate.set()
        wait_until(lambda: workspace.job(second["id"])["status"] in jobs.TERMINAL)
    finally:
        gate.set()
        stop()
    assert worker_threads() == []  # 停止函数能结束线程
    first_job, second_job = workspace.job(first["id"]), workspace.job(second["id"])
    assert (first_job["status"], first_job["error_code"], first_job["run_id"]) == ("interrupted", "service_restarted", None)
    assert (second_job["status"], second_job["mode"]) == ("needs_review", "rules")  # 线程没有随着第一个任务退出
    assert workspace.calls(first["id"]) == [] and business_counts(first["document_id"]) == NOTHING
    assert business_counts(second_document)["requirements"] == 3


def test_a_worker_defers_a_job_that_made_run_job_raise_and_keeps_going(workspace, monkeypatch, caplog):
    monkeypatch.setenv(jobs.WORKERS_VARIABLE, "1")  # 隔离夹具默认是 0：这里要真实的工作线程
    monkeypatch.setenv("CYBERTRON_LLM_API_KEY", KEY)
    monkeypatch.setattr(jobs_module, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(jobs_module, "DEFER_SECONDS", 0.3)  # 暂缓 0.3 秒（默认 30 秒）
    first = workspace.create(add_document("第一份"), "rules")
    second = workspace.create(add_document("第二份"), "rules")
    real_run_job = jobs_module.run_job

    def flaky(job_id: str, should_stop=None) -> bool:
        if job_id == first["id"]:
            raise RuntimeError(f"模拟认领之前的数据库错误 {KEY}")  # 任务还没被认领，仍在排队：暂缓之后可以重新取到它
        return real_run_job(job_id, should_stop)

    monkeypatch.setattr(jobs_module, "run_job", flaky)
    caplog.set_level(logging.ERROR, logger="uvicorn.error")
    stop = jobs.start_workers()
    try:
        wait_until(lambda: workspace.job(second["id"])["status"] in jobs.TERMINAL)
        assert error_logs(caplog) == [f"工作线程处理任务 {first['id']} 时出错：RuntimeError: 模拟认领之前的数据库错误 ***"]
        record = [item for item in caplog.records if item.name == "uvicorn.error" and item.levelno >= logging.ERROR][0]
        assert record.exc_info is None and "Traceback" not in caplog.text and KEY not in caplog.text  # 不带 traceback；密钥只剩遮蔽后的 ***
        time.sleep(0.1)  # 暂缓期内（又是好几轮取任务）：出错的任务没有被排在队首反复取出
        assert len(error_logs(caplog)) == 1
        wait_until(lambda: len(error_logs(caplog)) == 2)  # 暂缓期满之后才会重试
    finally:
        stop()
    assert worker_threads() == []
    assert workspace.job(second["id"])["status"] == "needs_review" and workspace.job(first["id"])["status"] == "queued"


def test_a_job_that_stopped_on_a_locked_database_is_settled_when_the_lock_is_released(workspace, monkeypatch, caplog):
    """认领之后单元落库和失败收尾都撞上写锁：异常冒出 run_job 之后，工作线程要补做收尾，任务不能永远停在"进行中"。"""
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    impatient_database(monkeypatch)
    document_id, other = add_document(), add_document("另一份")
    fake, gate = blocked_model(monkeypatch)
    job_id = workspace.create(document_id, "hybrid")["id"]
    caplog.set_level(logging.ERROR, logger="uvicorn.error")
    stop = start_one_worker(monkeypatch)
    monkeypatch.setattr(jobs_module, "DEFER_SECONDS", 2.0)  # 补做要等 2 秒：这段时间里用户来得及请求取消
    try:
        wait_until(lambda: len(fake.calls) == 1)  # 工作线程已经认领任务，模型卡在第一个单元
        assert workspace.state(job_id) == ("running", "extracting")
        with write_lock():
            gate.set()  # 单元返回：落库和随后的失败收尾都撞上写锁
            wait_until(lambda: len(error_logs(caplog)) == 1)
            assert error_logs(caplog) == [f"任务 {job_id} 的收尾没有写成，稍后补做：OperationalError: database is locked"]
            assert workspace.state(job_id) == ("running", "extracting")  # 锁还占着：收尾写不进去，只能先保持进行中
        asked = jobs.request_cancel(job_id)  # 锁放开之后、补做之前：用户看到任务卡住，请求取消
        assert (asked["status"], asked["cancel_requested"]) == ("running", True)
        other_job = workspace.create(other, "rules")["id"]
        wait_until(lambda: workspace.job(other_job)["status"] in jobs.TERMINAL)  # 工作线程没有跟着停下
        wait_until(lambda: workspace.job(job_id)["status"] in jobs.TERMINAL)
    finally:
        gate.set()
        stop()
    job = workspace.job(job_id)
    # 补做的是当时没写成的那个失败收尾：取消是在错误之后才请求的，没有任何检查点看到它，不改变结果
    assert (job["status"], job["stage"], job["error_code"], job["error"], job["run_id"]) == ("failed", None, "internal_error", "未预期的错误：OperationalError: database is locked", None)
    assert job["finished_at"] is not None and job["cancel_requested"] is True
    assert workspace.calls(job_id) == [] and business_counts(document_id) == NOTHING
    failed = [item for item in audits("analysis_job_failed") if item["job_id"] == job_id]
    assert len(failed) == 1 and failed[0]["error_code"] == "internal_error" and len(error_logs(caplog)) == 1
    assert jobs.run_job(job_id) is False  # 已结束：不会再被认领
    with pytest.raises(jobs.AnalysisError) as excinfo:
        jobs.request_cancel(job_id)
    assert excinfo.value.code == "job_finished"  # 界面上不会再一直显示"正在取消"


def test_a_cancel_settle_that_hit_a_locked_database_is_completed_as_cancelled(workspace, monkeypatch, caplog):
    """检查点看到取消之后，取消收尾撞上写锁：补做的还是那次取消收尾，不会改成失败。"""
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    impatient_database(monkeypatch)
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch)
    job_id = workspace.create(document_id, "hybrid")["id"]
    real_checkpoint = jobs_module.checkpoint
    # 这个连接在测试线程里建，由工作线程里的检查点拿去占锁：所以要允许跨线程使用
    holder = sqlite3.connect(database_path(), isolation_level=None, check_same_thread=False)
    taken = threading.Event()

    def checkpoint(inner_job_id: str, expected: str) -> str:
        try:
            return real_checkpoint(inner_job_id, expected)
        except jobs.JobStopped as exc:
            if exc.reason == "cancelled" and not taken.is_set():  # 取消刚被看到的那一刻，另一个写者占住了写锁
                holder.execute("BEGIN EXCLUSIVE")
                taken.set()
            raise

    monkeypatch.setattr(jobs_module, "checkpoint", checkpoint)
    caplog.set_level(logging.ERROR, logger="uvicorn.error")
    stop = start_one_worker(monkeypatch)
    try:
        wait_until(lambda: len(fake.calls) == 1)
        jobs.request_cancel(job_id)
        gate.set()  # 第一个单元照常落库；下一个检查点看到取消，取消收尾撞上写锁
        wait_until(lambda: len(error_logs(caplog)) == 2)  # 暂缓期满又试了一次，锁还占着
        assert error_logs(caplog) == [
            f"任务 {job_id} 的收尾没有写成，稍后补做：OperationalError: database is locked",
            f"任务 {job_id} 的收尾仍没有写成，稍后继续补做：OperationalError: database is locked",
        ]
        assert taken.is_set() and workspace.state(job_id) == ("running", "extracting")
        holder.rollback()  # 写者放开锁
        wait_until(lambda: workspace.job(job_id)["status"] in jobs.TERMINAL)
    finally:
        if taken.is_set():
            holder.rollback()
        holder.close()
        gate.set()
        stop()
    job = workspace.job(job_id)
    assert (job["status"], job["cancel_requested"], job["error_code"], job["error"], job["stage"]) == ("cancelled", True, None, None, None)
    assert len(fake.calls) == 1 and [row["unit_index"] for row in workspace.calls(job_id)] == [0]
    assert business_counts(document_id) == NOTHING
    assert [item for item in audits("analysis_job_cancelled") if item["job_id"] == job_id] == [{"job_id": job_id, "job_type": "extraction", "units_done": 1, "units_total": 3, "llm_calls": 1}]
    assert [item for item in audits("analysis_job_failed") if item["job_id"] == job_id] == []


def test_stopping_the_workers_does_not_wait_for_the_call_in_flight(workspace, monkeypatch, caplog):
    """服务关停：停止函数很快就返回，不等在途的那次模型调用；任务保持进行中，不记失败也不记取消，下次启动时被标成已中断。"""
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    fake, gate = blocked_model(monkeypatch)
    call_threads: list[threading.Thread] = []
    real_complete = fake.complete

    def complete(messages, response_model=None):
        call_threads.append(threading.current_thread())
        return real_complete(messages, response_model)

    monkeypatch.setattr(fake, "complete", complete)
    job_id = workspace.create(add_document(), "hybrid")["id"]
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    stop = start_one_worker(monkeypatch)
    try:
        wait_until(lambda: len(fake.calls) == 1)  # 工作线程认领了任务，模型卡在第一个单元
        started = time.monotonic()
        stop()
        assert time.monotonic() - started < jobs.STOP_TIMEOUT_SECONDS / 2  # 在途的调用还没返回，停止函数就已经返回了
        assert worker_threads() == []
        job = workspace.job(job_id)
        assert (job["status"], job["stage"], job["attempt"], job["cancel_requested"], job["error_code"], job["finished_at"]) == ("running", "extracting", 1, False, None, None)
        assert len(fake.calls) == 1  # 关停之后没有再提交第二个单元
        assert [(thread.name, thread.daemon) for thread in call_threads] == [("analysis-unit_0", True)]  # 调用跑在守护线程上：解释器退出不会等它
        assert call_threads[0].is_alive()
        assert [record.getMessage() for record in caplog.records if record.name == "uvicorn.error"] == [f"服务关停，任务 {job_id} 没有跑完：下次启动时会被标成已中断"]
        assert audits("analysis_job_failed") == [] and audits("analysis_job_cancelled") == []
        assert jobs.recover_interrupted_jobs() == [job_id]  # 下次启动
        assert (workspace.job(job_id)["status"], workspace.job(job_id)["error_code"]) == ("interrupted", "service_restarted")
    finally:
        gate.set()
        stop()
    for thread in call_threads:
        thread.join(10)
    assert not any(thread.is_alive() for thread in call_threads) and workspace.calls(job_id) == []  # 被放弃的那次调用返回之后什么都不写


EXIT_CHECK = '''
"""子进程：真实的工作线程、一个卡在一次很慢的模型调用上的任务、服务关停，然后主线程结束。"""
import json, os, sys, threading, time

root = sys.argv[1]
sys.path.insert(0, root)
sys.path.insert(0, os.path.join(root, "tests"))
from fastapi.testclient import TestClient
import server.jobs as jobs
from fakes import FakeLLM
from server.main import app


def slow(user):
    time.sleep(20)  # 一次要 20 秒才返回的模型调用
    return {"verdicts": [], "requirements": []}


fake = FakeLLM(slow)
jobs.get_llm = lambda: fake
content = "技术协议\\n设备应支持远程告警。\\n供应商必须提供中文测试报告。\\n".encode("utf-8")
with TestClient(app) as client:  # 启动时拉起工作线程，关停时停掉它们
    assert os.environ.get("CYBERTRON_LLM_BASE_URL") is None, "子进程不得读到任何模型配置"
    job_id = client.post("/api/documents", files={"file": ("慢模型.txt", content, "text/plain")}, data={"mode": "hybrid"}).json()["job"]["id"]
    deadline = time.time() + 30
    while not fake.calls:
        assert time.time() < deadline, "任务没有被认领"
        time.sleep(0.02)
    time.sleep(0.3)  # 认领的那次调用已经在途
    stopping = time.time()
print(json.dumps({"job_id": job_id, "shutdown_seconds": round(time.time() - stopping, 3), "alive": sorted(thread.name for thread in threading.enumerate() if thread.name.startswith("analysis-"))}), flush=True)
# 主线程到此结束。在途的调用跑在守护线程上：解释器退出不等它。
'''


def test_the_process_exits_without_waiting_for_a_model_call_in_flight(tmp_path):
    """解释器退出时不等在途的模型调用（它可能要几分钟才返回）：在子进程里走一遍"任务卡在调用上 → 服务关停 → 主线程结束"。"""
    script = tmp_path / "exit_check.py"
    script.write_text(EXIT_CHECK.strip() + "\n", encoding="utf-8")
    environment = {
        **os.environ, "CYBERTRON_DB_PATH": str(tmp_path / "exit.db"), "CYBERTRON_JOB_WORKERS": "1", "CYBERTRON_EMBEDDING_PROVIDER": "local",
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
    }
    assert environment["CYBERTRON_ENV_FILE"] and not Path(environment["CYBERTRON_ENV_FILE"]).exists()  # 隔离夹具给的：子进程不会读到 .env
    started = time.monotonic()
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), str(Path(__file__).resolve().parents[1])],
        capture_output=True, text=True, encoding="utf-8", timeout=90, env=environment, cwd=tmp_path,
    )
    elapsed = time.monotonic() - started
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout.strip().splitlines()[-1])
    assert report["shutdown_seconds"] < 2 and report["alive"] == ["analysis-unit_0"]  # 关停只等了工作线程，调用线程还在
    assert elapsed < 14, elapsed  # 在途的调用要 20 秒才返回：进程没有等它
    with connect(tmp_path / "exit.db") as conn:  # 进程已经退出：只读核对它留下的库
        row = conn.execute("SELECT status, attempt, units_done, llm_calls FROM analysis_jobs WHERE id = ?", (report["job_id"],)).fetchone()
        recorded = conn.execute("SELECT COUNT(*) FROM analysis_runs WHERE job_id = ?", (report["job_id"],)).fetchone()[0]
    assert tuple(row) == ("running", 1, 0, 0) and recorded == 0  # 任务保持进行中（下次启动时被标成已中断），被放弃的那次调用没有落进调用记录


# ---------- 配置 ----------


def test_job_limits_have_defaults_and_accept_overrides(monkeypatch):
    assert jobs.job_limits() == (500, 200000, 240.0, 1)
    for variable, value in ((jobs.MAX_CALLS_VARIABLE, "3"), (jobs.MAX_INPUT_TOKENS_VARIABLE, "1000"), (jobs.MAX_MINUTES_VARIABLE, "0.5"), (jobs.CONCURRENCY_VARIABLE, "2")):
        monkeypatch.setenv(variable, value)
    assert jobs.job_limits() == (3, 1000, 0.5, 2)


@pytest.mark.parametrize("variable, raw", [
    (jobs.MAX_CALLS_VARIABLE, "0"), (jobs.MAX_CALLS_VARIABLE, "2.5"), (jobs.MAX_INPUT_TOKENS_VARIABLE, "abc"),
    (jobs.MAX_MINUTES_VARIABLE, "0"), (jobs.MAX_MINUTES_VARIABLE, "-5"), (jobs.MAX_MINUTES_VARIABLE, "inf"), (jobs.CONCURRENCY_VARIABLE, "two"),
])
def test_invalid_budget_or_concurrency_settings_block_model_jobs_but_not_rules(client, monkeypatch, variable, raw):
    use_model(monkeypatch, FakeLLM(api_script))
    document_id = add_document()
    before, documents_before = len(rows("SELECT id FROM analysis_jobs")), len(client.get("/api/documents").json()["items"])
    monkeypatch.setenv(variable, raw)
    refused = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"})
    assert refused.status_code == 503 and refused.json()["detail"].startswith(f"模型或任务配置有误，未创建任务：{variable} 取值无效：{raw}（应为"), refused.text
    content = "测试技术协议\n设备应支持远程告警。\n".encode("utf-8")
    blocked = client.post("/api/documents", files={"file": ("预算写错.txt", content, "text/plain")}, data={"mode": "llm"})
    assert blocked.status_code == 503 and f"{variable} 取值无效：{raw}" in blocked.json()["detail"] and blocked.json()["detail"].startswith("模型服务不可用，文档未入库：")
    assert len(client.get("/api/documents").json()["items"]) == documents_before and len(rows("SELECT id FROM analysis_jobs")) == before  # 文档没有入库，也没有任务行
    rules = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "rules"})
    assert rules.status_code == 201  # 规则任务不读预算配置，不受影响
    jobs.run_job(rules.json()["id"])
    assert client.get(f"/api/analysis/jobs/{rules.json()['id']}").json()["status"] == "needs_review"


@pytest.mark.parametrize("raw, expected", [("1", 1), ("0", 0), ("4", 4)])
def test_worker_count_is_a_non_negative_integer(monkeypatch, raw, expected):
    monkeypatch.setenv(jobs.WORKERS_VARIABLE, raw)
    assert jobs.worker_count() == expected


def test_worker_count_defaults_to_one_and_rejects_everything_else(monkeypatch):
    monkeypatch.delenv(jobs.WORKERS_VARIABLE, raising=False)
    assert jobs.worker_count() == 1
    for raw in ("two", "-1", "1.5"):
        monkeypatch.setenv(jobs.WORKERS_VARIABLE, raw)
        with pytest.raises(RuntimeError, match=f"{jobs.WORKERS_VARIABLE} 取值无效：{raw}（应为不小于 0 的整数）"):
            jobs.worker_count()


@pytest.mark.parametrize("raw", ["two", "-1", "1.5"])
def test_invalid_worker_count_fails_startup_before_the_database_is_touched(tmp_path, monkeypatch, raw):
    database = tmp_path / "startup.db"
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(database))
    monkeypatch.setenv(jobs.WORKERS_VARIABLE, raw)
    with pytest.raises(RuntimeError, match=f"{jobs.WORKERS_VARIABLE} 取值无效：{raw}（应为不小于 0 的整数）"):
        with TestClient(app):
            pass
    assert not database.exists()  # 在迁移之前就失败：说明是哪一项写错了，连数据库都没有创建


# ---------- 密钥 ----------


def test_secrets_in_exception_messages_never_reach_the_job_the_audit_or_the_call_records(workspace, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_API_KEY", KEY)
    use_model(monkeypatch, FakeLLM(lambda user: failing_script(user, f"模型服务拒绝请求（401）：invalid api key: {KEY}")))
    document_id = add_document()
    job_id = workspace.create(document_id, "hybrid")["id"]
    jobs.run_job(job_id)
    job = workspace.job(job_id)
    assert job["error"] == "第 1 个单元调用失败：模型服务拒绝请求（401）：invalid api key: ***"
    assert workspace.calls(job_id)[0]["error"] == "模型服务拒绝请求（401）：invalid api key: ***"
    seen = json.dumps([job, workspace.calls(job_id), audits("analysis_job_failed"), audits("analysis_job_created")], ensure_ascii=False)
    assert KEY not in seen and "***" in seen


def test_long_errors_are_clipped_to_500_characters_without_leaving_half_a_key(workspace, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_API_KEY", "abcdefgh12345678")
    assert jobs.clip("x" * 497 + "abcdefgh12345678" + "y", 500) == "x" * 497 + "***"  # 先遮蔽后截断：完整的密钥不会被截成半截
    assert jobs.clip("x" * 497 + "abcde" + "y", 500) == "x" * 497  # 文本末尾本来就带着一段密钥的开头（服务端只回显了半截）：一并去掉
    assert jobs.clip("x" * 499 + "abcde", 500) == "x" * 499
    assert jobs.clip("前缀 abcdefgh12345678 后缀", 500) == "前缀 *** 后缀"
    assert jobs.clip("短短的说明", 500) == "短短的说明"
    use_model(monkeypatch, FakeLLM(lambda user: failing_script(user, "原因" * 400)))
    job_id = workspace.create(add_document(), "hybrid")["id"]
    jobs.run_job(job_id)
    job = workspace.job(job_id)
    assert len(job["error"]) == 500 and job["error"].startswith("第 1 个单元调用失败：原因")


# ---------- 上传与文档接口 ----------


def test_upload_creates_a_queued_job_and_extracts_nothing_in_the_request(client):
    content = "测试技术协议\n设备应支持远程告警。\n供应商必须提供中文测试报告。\n".encode("utf-8")
    runs_before = len(rows("SELECT id FROM extraction_runs"))
    uploaded = client.post("/api/documents", files={"file": ("测试协议.txt", content, "text/plain")}, data={"mode": "rules"})
    assert uploaded.status_code == 201, uploaded.text
    body = uploaded.json()
    assert set(body) == {"id", "name", "page_count", "block_count", "parser", "job"}
    assert (body["name"], body["page_count"], body["block_count"], body["parser"]["blocks"]) == ("测试协议.txt", 1, 3, 3)
    job = body["job"]
    assert set(job) == JOB_KEYS  # 任务对象的键集合恰好是契约的 28 个
    assert (job["status"], job["stage"], job["attempt"], job["cancel_requested"], job["mode"]) == ("queued", None, 0, False, "rules")
    assert (job["units_total"], job["units_done"], job["llm_calls"], job["prompt_tokens"], job["completion_tokens"], job["elapsed_ms"]) == (0, 0, 0, 0, 0, 0)
    assert (job["document_id"], job["job_type"], job["requirement_id"]) == (body["id"], "extraction", None)
    assert (job["provider"], job["model"], job["prompt_version"], job["reasoning_effort"]) == (None, None, None, None)  # 规则任务全为空
    assert (job["error_code"], job["error"], job["result"], job["run_id"], job["retry_of_job_id"], job["started_at"], job["finished_at"]) == (None,) * 7
    assert len(job["input_hash"]) == 64 and job["created_at"]
    assert rows("SELECT requirement_count FROM documents WHERE id = ?", (body["id"],))[0]["requirement_count"] == 0  # 请求内不抽取
    assert len(rows("SELECT id FROM extraction_runs")) == runs_before
    assert jobs.run_job(job["id"]) is True
    done = client.get(f"/api/analysis/jobs/{job['id']}").json()
    assert set(done) == JOB_KEYS and (done["status"], done["attempt"], done["stage"]) == ("needs_review", 1, None)
    assert done["result"] == {"run_id": done["run_id"], "requirements_created": 2, "duplicates_existing": 0, "needs_review": 0}  # 不带 stats
    assert done["started_at"] and done["finished_at"] and done["elapsed_ms"] >= 0
    run = client.get(f"/api/runs/{done['run_id']}").json()
    assert (run["job_id"], run["mode"], run["status"]) == (job["id"], "rules", "completed")
    assert rows("SELECT job_id FROM extraction_runs WHERE id = ?", (done["run_id"],))[0]["job_id"] == job["id"]
    assert client.get(f"/api/documents/{body['id']}/runs").json()["items"][0]["job_id"] == job["id"]
    assert client.get(f"/api/runs/{uuid.uuid4()}").status_code == 404
    duplicate = client.post("/api/documents", files={"file": ("重复文件.txt", content, "text/plain")}, data={"mode": "rules"})
    assert duplicate.status_code == 400
    assert client.post("/api/documents", files={"file": ("m.txt", content, "text/plain")}, data={"mode": "magic"}).status_code == 400


def test_upload_refuses_a_document_that_produced_no_blocks(client, monkeypatch):
    import server.main as main_module

    monkeypatch.setattr(main_module, "parse_document", lambda filename, payload, digest: DocumentModel(filename=filename, document_hash=digest, pages=[Page(1)], blocks=[]))
    blocked = client.post("/api/documents", files={"file": ("空壳.txt", b"x", "text/plain")}, data={"mode": "rules"})
    assert blocked.status_code == 409 and blocked.json()["detail"] == "该文档由旧版本解析，没有块信息，请删除后重新上传"
    assert len(client.get("/api/documents").json()["items"]) == 2  # 建不了任务的文档不入库


def test_document_rows_carry_the_latest_job_and_details_the_five_most_recent(client, monkeypatch):
    use_model(monkeypatch, FakeLLM(api_script))
    document_id = add_document()
    job_ids = []
    for _ in range(7):  # 每个任务跑完再建下一个：进行中的任务不会重复创建
        created = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"})
        assert created.status_code == 201, created.text
        job_ids.append(created.json()["id"])
        jobs.run_job(created.json()["id"])
    legacy = add_document("没有任何任务的旧文档", with_blocks=False)
    listed = {item["id"]: item for item in client.get("/api/documents").json()["items"]}
    latest = client.get(f"/api/analysis/jobs/{job_ids[-1]}").json()
    assert listed[document_id]["last_job"] == {key: latest[key] for key in SUMMARY_KEYS}
    assert listed[legacy]["last_job"] is None  # 文档没有任何任务时为 null
    detail = client.get(f"/api/documents/{document_id}").json()
    assert [job["id"] for job in detail["jobs"]] == job_ids[::-1][:5]  # 最近 5 个，新的在前
    assert all(set(job) == JOB_KEYS for job in detail["jobs"])
    assert len(detail["runs"]) == 5 and all(run["job_id"] for run in detail["runs"])
    assert len(rows("SELECT id FROM analysis_runs WHERE job_id IN (SELECT id FROM analysis_jobs WHERE document_id = ?)", (document_id,))) == 7
    assert client.delete(f"/api/documents/{document_id}").json()["deleted"] is True
    assert rows("SELECT COUNT(*) AS n FROM analysis_jobs WHERE document_id = ?", (document_id,))[0]["n"] == 0
    assert rows("SELECT COUNT(*) AS n FROM analysis_runs")[0]["n"] == 0  # 调用记录随任务一并消失


def _current_jobs(client, document_id: str) -> tuple[dict, list[dict]]:
    """文档行的当前任务摘要，和文档详情里的任务列表：两者第一个必须是同一个任务。"""
    listed = {item["id"]: item for item in client.get("/api/documents").json()["items"]}[document_id]
    detail = client.get(f"/api/documents/{document_id}").json()
    assert detail["jobs"][0]["id"] == listed["last_job"]["id"] and set(listed["last_job"]) == SUMMARY_KEYS
    return listed["last_job"], detail["jobs"]


@pytest.mark.parametrize("model_outcome", ["needs_review", "failed"])
def test_a_running_job_stays_the_current_job_while_a_later_job_of_another_mode_finishes_first(client, monkeypatch, model_outcome):
    """同一文档上较早发起的模型任务还在调用时，后建的规则任务先结束：文档行和详情仍然跟着还在运行的那个，不让它从界面上消失。

    都结束之后显示最近结束的那个：模型任务最后结束，先结束的规则任务不会把它的结果或失败盖住。
    """
    document_id = add_document()
    fake, gate = blocked_model(monkeypatch, api_script if model_outcome == "needs_review" else failing_script)
    model_job = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"}).json()["id"]
    with run_in_background(model_job, gate):
        wait_until(lambda: len(fake.calls) == 1)  # 模型任务进行中
        rules_job = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "rules"}).json()["id"]  # 不同模式可以同时建
        jobs.run_job(rules_job)
        assert (jobs.get_job(rules_job)["status"], jobs.get_job(model_job)["status"]) == ("needs_review", "running")
        current, listed = _current_jobs(client, document_id)
        assert (current["id"], current["mode"], current["status"], current["cancel_requested"]) == (model_job, "hybrid", "running", False)  # 不是先结束的规则任务
        assert [(job["id"], job["mode"], job["status"]) for job in listed] == [(model_job, "hybrid", "running"), (rules_job, "rules", "needs_review")]
        queued_job = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "llm"}).json()["id"]
        current, listed = _current_jobs(client, document_id)  # 两个进行中：最近创建的排在最前
        assert (current["id"], current["status"]) == (queued_job, "queued") and [job["id"] for job in listed] == [queued_job, model_job, rules_job]
        assert client.post(f"/api/analysis/jobs/{queued_job}/cancel").status_code == 200
        current, _ = _current_jobs(client, document_id)
        assert (current["id"], current["status"]) == (model_job, "running")  # 排队的那个取消之后，行内又是还在运行的模型任务
        gate.set()
    assert jobs.get_job(model_job)["status"] == model_outcome
    current, listed = _current_jobs(client, document_id)
    assert (current["id"], current["status"], current["error_code"]) == (model_job, model_outcome, None if model_outcome == "needs_review" else "llm_call_failed")
    assert [job["id"] for job in listed] == [model_job, queued_job, rules_job]  # 都结束了：按结束时间新的在前


def test_model_modes_are_refused_for_documents_without_any_model_text(client, monkeypatch):
    use_model(monkeypatch, FakeLLM(api_script))
    scanned = add_document("扫描件", ["第 1 页", ""], ["header_footer", "image_only_page"])
    before = len(rows("SELECT id FROM analysis_jobs"))
    for mode in ("llm", "hybrid"):
        refused = client.post("/api/analysis/jobs", json={"document_id": scanned, "mode": mode})
        assert refused.status_code == 409 and refused.json()["detail"] == "该文档没有可送入模型的文本块（可能只有扫描页、页眉页脚）"
    assert len(rows("SELECT id FROM analysis_jobs")) == before  # 创建即拒绝：不产生必然失败的任务
    rules = client.post("/api/analysis/jobs", json={"document_id": scanned, "mode": "rules"})
    assert rules.status_code == 201 and rules.json()["units_total"] == 0


# ---------- 假模型服务的开关 ----------


def test_fake_server_delay_and_failure_switches_take_effect(monkeypatch):
    seen: list[str] = []
    delays: list[float] = []  # 应答每个请求时生效的延迟秒数
    sleeps: list[float] = []  # 假服务真正 sleep 的秒数
    handled: list[float] = []  # 假服务应答每个请求花掉的时间（在服务端量）
    real_answer, real_sleep = fake_llm_server.answer, time.sleep

    def recording(content: str):
        seen.append(content)  # 假服务收到并应答的每一个请求
        delays.append(fake_llm_server.DELAY_SECONDS)
        started = time.perf_counter()
        try:
            return real_answer(content)
        finally:
            handled.append(time.perf_counter() - started)

    def sleeping(seconds: float):
        sleeps.append(seconds)
        return real_sleep(seconds)

    monkeypatch.setattr(fake_llm_server, "answer", recording)
    monkeypatch.setattr(time, "sleep", sleeping)
    monkeypatch.setattr(fake_llm_server.Handler, "log_message", lambda *args, **kwargs: None)
    server = HTTPServer(("127.0.0.1", 0), fake_llm_server.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/v1"
    try:
        question = {"messages": [{"role": "user", "content": "含 应 字的单元"}]}
        plain = httpx.post(f"{base}/chat/completions", json=question, timeout=10)
        monkeypatch.setattr(fake_llm_server, "DELAY_SECONDS", 0.4)  # 相当于命令行的 --delay-ms 400
        delayed = httpx.post(f"{base}/chat/completions", json=question, timeout=10)
        assert (plain.status_code, delayed.status_code) == (200, 200)
        # 不拿两个请求在客户端的耗时做差：机器忙时对照组的请求自己就会变慢（建连和调度的时间都算在里面）。
        # 只看服务端这一侧：应答时生效的延迟、真正 sleep 的秒数（对照请求一次都没有）、应答花掉的时间不少于设定值。
        assert delays == [0.0, 0.4] and sleeps == [0.4]
        assert len(handled) == 2 and handled[1] >= 0.4
        monkeypatch.setattr(fake_llm_server, "DELAY_SECONDS", 0.0)
        for key, value in {"CYBERTRON_LLM_BASE_URL": base, "CYBERTRON_LLM_MODEL": "fake-chat", "CYBERTRON_LLM_RETRIES": "1"}.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr("time.sleep", lambda seconds: None)  # 重试之间的退避不等
        monkeypatch.setattr(fake_llm_server, "FAIL_SUBSTRING", "失败标记")  # 相当于命令行的 --fail-substring
        with pytest.raises(LLMError, match="模型服务返回 500"):
            OpenAICompatibleLLM().complete([{"role": "user", "content": "带着失败标记的单元"}], UnitExtraction)
        assert seen.count("带着失败标记的单元") == 2  # 500 被适配器识别为可重试错误：按配置重试了一次才放弃
        assert OpenAICompatibleLLM().complete(question["messages"], UnitExtraction).parsed is not None  # 不含标记的请求照常
    finally:
        server.shutdown()
        server.server_close()
