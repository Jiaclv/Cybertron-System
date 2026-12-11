"""符合性建议任务与检索重排任务：建任务的规则、没有模型时的明确拒绝、预算、调用记录、取消 / 被接管 / 重启、专用工作线程、阶段，以及检索页的重排入口。

夹具与助手的写法沿用 tests/test_jobs.py：每个用例用自己的临时库，工作线程数为 0，任务由测试用 server.jobs.run_job 同步驱动；
需要真实线程的用例自己改回 1。不读 .env、不调用真实模型：向量用本地哈希向量，模型返回用 tests/fakes.py 的 FakeLLM。

红线（每一条都有用例）：没有模型时建任务被明确拒绝，不会悄悄退回别的通道；模型不可用时任务以失败结束，不写任何建议；
阶段只用于显示，不编造进度；服务关停不等在途的模型调用，没跑完的任务下次启动时被标成已中断。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

import server.jobs as jobs_module
from fakes import FORGED_EVIDENCE_ID, FakeLLM, fake_compliance, fake_rerank
from server import jobs
from server.db import connect, now, transaction
from server.embeddings.local import LocalHashEmbedding
from server.llm.base import LLMError
from server.main import app
from server.services import compliance
from test_jobs import JOB_KEYS, add_document, api_script, run_in_background, start_one_worker, wait_until

PAST = (date.today() - timedelta(days=300)).isoformat()
PRODUCT = {"kind": "product_data", "title": "给这条需求准备的证据", "source_ref": "S13-240 产品数据表 · 第 3 页", "scope": {"型号": "S13-240"}, "valid_from": PAST}
NOT_CONFIGURED_COMPLIANCE = "LLM 未配置：生成符合性建议需要模型，请在 .env 中配置模型后重启"
NOT_CONFIGURED_RERANK = "LLM 未配置：LLM 重排需要模型，请在 .env 中配置模型后重启"


def model(compliance_script=fake_compliance, rerank_script=fake_rerank):
    """假模型的脚本：抽取请求按 tests/test_jobs.py 的 api_script 应答，其余按用户消息第一行分派给重排或符合性建议。"""
    def script(user: str) -> dict:
        if "[BLOCK " in user:
            return api_script(user)
        return rerank_script(user) if user.startswith(compliance.RERANK_TASK) else compliance_script(user)

    return script


def use_model(monkeypatch, script=model(), gate: threading.Event | None = None) -> FakeLLM:
    fake = FakeLLM(script, gate=gate)
    monkeypatch.setattr(jobs_module, "get_llm", lambda: fake)
    return fake


def failing(user: str) -> dict:
    raise LLMError("假模型：服务不可用", prompt_tokens=7, completion_tokens=3)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "compliance-jobs.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_DIM", "256")
    fake = FakeLLM(model())
    monkeypatch.setattr(jobs_module, "get_llm", lambda: fake)
    with TestClient(app) as test_client:
        yield test_client


# ---------- 助手 ----------


def pick(client, contains: str) -> dict:
    return next(item for item in client.get("/api/requirements").json()["items"] if contains in item["original_text"])


def add_evidence(client, target) -> dict:
    """一条适用的证据：正文里带着这条需求的那句话。"""
    created = client.post("/api/evidence", json={**PRODUCT, "content": f"{target['original_text']}这一条是给它准备的产品资料。"})
    assert created.status_code == 201, created.text
    return created.json()


def create(client, target, rerank: bool | None = False):
    """发起符合性建议任务。rerank 为 None 时不带请求体。"""
    return client.post(f"/api/requirements/{target['id']}/compliance-suggestions", json=None if rerank is None else {"rerank": rerank})


def job_of(client, job_id: str) -> dict:
    return client.get(f"/api/analysis/jobs/{job_id}").json()


def rows(sql: str, params=()) -> list[dict]:
    with connect() as conn:
        return [dict(row) for row in conn.execute(sql, params)]


def audits(action: str) -> list[dict]:
    return [json.loads(row["detail"]) for row in rows("SELECT detail FROM audit_events WHERE action = ? ORDER BY id", (action,))]


def created_jobs(job_type: str) -> list[dict]:
    return [item for item in audits("analysis_job_created") if item["job_type"] == job_type]


def job_audits(action: str, job_id: str) -> list[dict]:
    return [item for item in audits(action) if item["job_id"] == job_id]


def calls(job_id: str) -> list[dict]:
    return rows("SELECT * FROM analysis_runs WHERE job_id = ? ORDER BY rowid", (job_id,))


def suggestions(requirement_id: str) -> list[dict]:
    return rows("SELECT * FROM compliance_suggestions WHERE requirement_id = ? ORDER BY rowid", (requirement_id,))


def compliance_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name.startswith("compliance-worker-")]


def insert_job(job_type: str, status: str = "queued", *, requirement_id=None, inputs: dict | None = None) -> str:
    """不经接口，直接写一行符合性或重排任务：用来造遗留任务。"""
    job_id = str(uuid.uuid4())
    with transaction() as conn:
        conn.execute(
            "INSERT INTO analysis_jobs(id, job_type, document_id, requirement_id, mode, status, stage, attempt, cancel_requested, units_total, input_hash, provider, model, prompt_version, result_json, created_at, input_json)"
            " VALUES(?,?,NULL,?,'llm',?,NULL,?,0,1,?,'fake','fake-model',?,'{}',?,?)",
            (job_id, job_type, requirement_id, status, 0 if status == "queued" else 1, "0" * 64, compliance.COMPLIANCE_PROMPT_VERSION, now(), json.dumps(inputs or {})),
        )
    return job_id


# ---------- 建任务 ----------


def test_creating_a_job_returns_201_with_the_full_job_object_and_an_audit(client):
    target = pick(client, "雷电冲击试验")
    response = create(client, target, rerank=True)
    assert response.status_code == 201 and set(response.json()) == JOB_KEYS
    job = response.json()
    # 任务不属于任何文档：文档列表每行的"当前任务"按文档取，带上文档 id 会顶掉文档行里真正的抽取任务
    assert (job["job_type"], job["document_id"], job["requirement_id"], job["mode"], job["status"], job["stage"], job["attempt"]) == ("compliance", None, target["id"], "llm", "queued", None, 0)
    assert (job["units_total"], job["units_done"], job["llm_calls"], job["cancel_requested"], job["prompt_version"]) == (2, 0, 0, False, "compliance-v1")  # 计划的调用上限：重排一次、建议一次
    assert (job["provider"], job["model"], job["reasoning_effort"]) == ("fake", "fake-model", None)
    assert job["input_hash"] == compliance.task_input_hash({"job_type": "compliance", "requirement_id": target["id"], "requirement_revision": target["revision"], "prompt_version": "compliance-v1", "rerank": True})
    assert (job["error_code"], job["error"], job["result"], job["retry_of_job_id"], job["run_id"], job["started_at"], job["finished_at"], job["elapsed_ms"]) == (None, None, None, None, None, None, None, 0)
    assert created_jobs("compliance") == [{"job_id": job["id"], "job_type": "compliance", "mode": "llm", "document_id": None, "requirement_id": target["id"], "rerank": True, "retry_of_job_id": None, "model": "fake-model"}]
    assert suggestions(target["id"]) == []  # 发起任务本身不写任何建议


def test_the_request_body_is_optional_and_anything_else_is_refused(client):
    target = pick(client, "雷电冲击试验")
    without_body = client.post(f"/api/requirements/{target['id']}/compliance-suggestions")
    assert without_body.status_code == 201 and without_body.json()["units_total"] == 1  # 不带请求体就是不重排
    for body in ({"rerank": "maybe"}, {"rerank": None}, {"rerank": True, "extra": 1}, [True]):
        refused = client.post(f"/api/requirements/{target['id']}/compliance-suggestions", json=body)
        assert refused.status_code == 422 and isinstance(refused.json()["detail"], list), body
    assert len(created_jobs("compliance")) == 1


def test_the_same_request_while_the_job_is_active_returns_200_and_the_same_job(client):
    target = pick(client, "雷电冲击试验")
    first = create(client, target, rerank=False).json()
    again = create(client, target, rerank=False)
    assert again.status_code == 200 and again.json()["id"] == first["id"]
    bodyless = client.post(f"/api/requirements/{target['id']}/compliance-suggestions")
    assert bodyless.status_code == 200 and bodyless.json()["id"] == first["id"]
    other = create(client, target, rerank=True)  # 另一个重排选项是另一个任务
    assert other.status_code == 201 and other.json()["id"] != first["id"]
    assert len(created_jobs("compliance")) == 2  # 重复的请求不写第二条审计
    # 任务结束后同一个请求可以再发起；请求取消之后的任务也不算进行中
    assert jobs.run_job(first["id"]) is True
    assert create(client, target, rerank=False).status_code == 201
    other_id = other.json()["id"]
    assert client.post(f"/api/analysis/jobs/{other_id}/cancel").json()["status"] == "cancelled"
    assert create(client, target, rerank=True).status_code == 201
    assert len(created_jobs("compliance")) == 4


def test_a_different_requirement_never_shares_the_job(client):
    first, second = pick(client, "雷电冲击试验"), pick(client, "设计图纸")
    one = create(client, first).json()
    two = create(client, second)
    assert two.status_code == 201 and two.json()["id"] != one["id"] and two.json()["requirement_id"] == second["id"]


def test_without_a_model_the_request_is_refused_and_nothing_is_created(client, monkeypatch):
    target = pick(client, "雷电冲击试验")
    monkeypatch.setattr(jobs_module, "get_llm", lambda: None)
    refused = create(client, target, rerank=True)
    assert (refused.status_code, refused.json()["detail"]) == (409, NOT_CONFIGURED_COMPLIANCE)
    assert created_jobs("compliance") == [] and suggestions(target["id"]) == []

    def broken():
        raise LLMError("CYBERTRON_LLM_REASONING_EFFORT 取值无效：deeper")

    monkeypatch.setattr(jobs_module, "get_llm", broken)
    refused = create(client, target)
    assert refused.status_code == 503 and refused.json()["detail"] == "模型或任务配置有误，未创建任务：CYBERTRON_LLM_REASONING_EFFORT 取值无效：deeper"
    # 配置有问题是每次都报，不会报过一次之后被当成"未配置"
    assert create(client, target).status_code == 503 and created_jobs("compliance") == []


def test_the_planned_call_count_must_fit_the_call_budget(client, monkeypatch):
    target = pick(client, "雷电冲击试验")
    monkeypatch.setenv(jobs.MAX_CALLS_VARIABLE, "1")
    refused = create(client, target, rerank=True)
    assert (refused.status_code, refused.json()["detail"]) == (409, f"计划调用数 2 超过调用上限 1（{jobs.MAX_CALLS_VARIABLE}），未创建任务。请调大上限后重试。")
    assert created_jobs("compliance") == []
    assert create(client, target, rerank=False).status_code == 201  # 一次调用在上限之内


def test_an_unknown_requirement_is_404(client):
    refused = client.post(f"/api/requirements/{uuid.uuid4()}/compliance-suggestions", json={"rerank": True})
    assert (refused.status_code, refused.json()["detail"]) == (404, "需求不存在")
    assert created_jobs("compliance") == []


# ---------- 任务跑完之后 ----------


def test_without_usable_evidence_the_job_ends_in_needs_review_without_calling_the_model(client):
    target = pick(client, "雷电冲击试验")
    fake = jobs_module.get_llm()
    job_id = create(client, target, rerank=True).json()["id"]
    assert jobs.run_job(job_id) is True
    job = job_of(client, job_id)
    assert (job["status"], job["stage"], job["attempt"], job["units_total"], job["units_done"], job["llm_calls"], job["prompt_tokens"], job["completion_tokens"]) == ("needs_review", None, 1, 2, 0, 0, 0, 0)
    assert job["finished_at"] is not None and job["elapsed_ms"] >= 0 and job["run_id"] is None  # 符合性任务不产生抽取运行
    suggestion, = suggestions(target["id"])
    assert job["result"] == {"suggestion_id": suggestion["id"], "status": "unknown", "validation_status": "unknown_no_evidence"}
    assert fake.calls == [] and calls(job_id) == []
    assert audits("compliance_suggestion_generated") == [{"suggestion_id": suggestion["id"], "job_id": job_id, "status": "unknown", "validation_status": "unknown_no_evidence", "model": None}]
    assert job_audits("analysis_job_failed", job_id) == [] and job_audits("analysis_job_cancelled", job_id) == []


def test_each_model_call_leaves_one_record_on_its_own_daemon_thread_and_the_job_counts_them(client, monkeypatch):
    target = pick(client, "雷电冲击试验")
    item = add_evidence(client, target)
    fake = jobs_module.get_llm()
    threads: list[tuple[str, bool]] = []
    real_complete = fake.complete

    def complete(messages, response_model=None):
        threads.append((threading.current_thread().name, threading.current_thread().daemon))
        return real_complete(messages, response_model)

    monkeypatch.setattr(fake, "complete", complete)
    job_id = create(client, target, rerank=True).json()["id"]
    assert jobs.run_job(job_id) is True
    job = job_of(client, job_id)
    assert job["status"] == "needs_review", job["error"]
    assert (job["units_total"], job["units_done"], job["llm_calls"], job["prompt_tokens"], job["completion_tokens"]) == (2, 2, 2, 240, 120)
    assert threads == [("rerank-call-0", True), ("compliance-call-1", True)]  # 先重排后建议，各自一行；守护线程不拦住进程退出
    records = calls(job_id)
    assert [(row["stage"], row["unit_index"], row["validation_status"], row["accepted"], row["rejected"], row["error"], row["prompt_version"]) for row in records] == [
        ("rerank", 0, "applied", 1, 0, None, "rerank-v1"), ("compliance", 1, "accepted", 1, 0, None, "compliance-v1"),
    ]
    assert (records[0]["provider"], records[0]["model"], records[0]["block_ids_json"], records[0]["reasoning_effort"]) == ("fake", "fake-model", "[]", None)
    for row in records:  # 调用记录里只有需求的 id 和证据的引用，没有任何正文
        assert json.loads(row["context_json"]) == {"requirement_id": target["id"], "evidence_refs": [f"evidence:{item['id']}"]}
    assert records[0]["output_text"] == json.dumps(fake_rerank(fake.calls[0]), ensure_ascii=False)
    without_rerank = create(client, target).json()["id"]
    assert jobs.run_job(without_rerank) is True
    assert threads[2:] == [("compliance-call-0", True)] and [row["unit_index"] for row in calls(without_rerank)] == [0]


@pytest.mark.parametrize(("failing_stage", "expected"), [("rerank", [("rerank", "error")]), ("compliance", [("rerank", "applied"), ("compliance", "error")])])
def test_a_failed_call_is_recorded_too_and_fails_the_job_without_a_suggestion(client, monkeypatch, failing_stage, expected):
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    use_model(monkeypatch, model(**{f"{failing_stage}_script": failing}))
    job_id = create(client, target, rerank=True).json()["id"]
    assert jobs.run_job(job_id) is True
    job = job_of(client, job_id)
    assert (job["status"], job["error_code"], job["error"]) == ("failed", "llm_call_failed", f"{'重排' if failing_stage == 'rerank' else '符合性建议'}调用失败：假模型：服务不可用")
    assert [(row["stage"], row["validation_status"], row["error"]) for row in calls(job_id)] == [(stage, status, "假模型：服务不可用" if status == "error" else None) for stage, status in expected]
    assert (job["llm_calls"], job["units_done"], job["prompt_tokens"]) == (len(expected), len(expected), 120 * (len(expected) - 1) + 7)  # 失败的调用同样计账
    assert suggestions(target["id"]) == [] and audits("compliance_suggestion_generated") == []
    assert job_audits("analysis_job_failed", job_id) == [{"job_id": job_id, "job_type": "compliance", "mode": "llm", "error_code": "llm_call_failed", "error": job["error"], "units_done": len(expected), "units_total": 2, "llm_calls": len(expected)}]


# ---------- 取消 ----------


def test_cancelling_a_queued_job_cancels_it_at_once_and_it_is_never_run(client):
    target = pick(client, "雷电冲击试验")
    fake = jobs_module.get_llm()
    job_id = create(client, target, rerank=True).json()["id"]
    cancelled = client.post(f"/api/analysis/jobs/{job_id}/cancel")
    assert cancelled.status_code == 200 and set(cancelled.json()) == JOB_KEYS
    assert (cancelled.json()["status"], cancelled.json()["cancel_requested"], cancelled.json()["stage"], cancelled.json()["error_code"], cancelled.json()["finished_at"] is not None) == ("cancelled", True, None, None, True)
    again = client.post(f"/api/analysis/jobs/{job_id}/cancel")
    assert again.status_code == 200 and again.json()["status"] == "cancelled"  # 已取消的任务再取消是幂等的
    assert jobs.run_job(job_id) is False  # 工作线程不会再运行它
    assert fake.calls == [] and calls(job_id) == [] and suggestions(target["id"]) == []
    assert job_audits("analysis_job_cancelled", job_id) == [{"job_id": job_id, "job_type": "compliance", "units_done": 0, "units_total": 2, "llm_calls": 0}]


def test_a_cancel_requested_while_the_model_is_generating_ends_cancelled_without_a_suggestion(client, monkeypatch):
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    gate = threading.Event()
    fake = use_model(monkeypatch, gate=gate)
    job_id = create(client, target).json()["id"]
    with run_in_background(job_id, gate):
        wait_until(lambda: len(fake.calls) == 1)
        running = job_of(client, job_id)
        assert (running["status"], running["stage"], running["attempt"], running["elapsed_ms"] >= 0) == ("running", "suggesting", 1, True)  # 阶段如实显示模型正在生成
        asked = client.post(f"/api/analysis/jobs/{job_id}/cancel")
        assert asked.status_code == 200 and (asked.json()["cancel_requested"], asked.json()["status"], asked.json()["stage"]) == (True, "running", "suggesting")  # 进行中的任务只置标记
        gate.set()
    done = job_of(client, job_id)
    assert (done["status"], done["cancel_requested"], done["stage"], done["error_code"], done["result"]) == ("cancelled", True, None, None, None)
    assert len(fake.calls) == 1
    assert [(row["stage"], row["validation_status"]) for row in calls(job_id)] == [("compliance", "accepted")]  # 取消之前已经返回的调用照实记录
    assert suggestions(target["id"]) == [] and audits("compliance_suggestion_generated") == []  # 建议没有写入
    assert job_audits("analysis_job_cancelled", job_id) == [{"job_id": job_id, "job_type": "compliance", "units_done": 1, "units_total": 1, "llm_calls": 1}] and job_audits("analysis_job_failed", job_id) == []


def test_a_cancel_requested_and_then_the_call_fails_still_ends_cancelled(client, monkeypatch):
    """请求取消时在途的那次调用失败：是用户取消了任务，收尾之前的检查点看到取消，按取消收尾。"""
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    gate = threading.Event()
    fake = use_model(monkeypatch, model(compliance_script=failing), gate=gate)
    job_id = create(client, target).json()["id"]
    with run_in_background(job_id, gate):
        wait_until(lambda: len(fake.calls) == 1)
        assert client.post(f"/api/analysis/jobs/{job_id}/cancel").status_code == 200
        gate.set()  # 在途的调用这时返回：失败
    done = job_of(client, job_id)
    assert (done["status"], done["cancel_requested"], done["error_code"], done["error"]) == ("cancelled", True, None, None)
    assert [(row["stage"], row["validation_status"], row["error"]) for row in calls(job_id)] == [("compliance", "error", "假模型：服务不可用")]
    assert job_audits("analysis_job_failed", job_id) == [] and job_audits("analysis_job_cancelled", job_id) == [{"job_id": job_id, "job_type": "compliance", "units_done": 1, "units_total": 1, "llm_calls": 1}]


def test_a_cancel_requested_just_before_the_commit_leaves_no_suggestion(client, monkeypatch):
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    job_id = create(client, target).json()["id"]
    real_transition = jobs_module.transition

    def transition(inner_job_id: str, expected: str, to: str, **fields) -> None:
        if to == "validating":  # 模型已经返回、任务正要转成"校验并写入"：用户这时点了取消
            with transaction() as conn:
                conn.execute("UPDATE analysis_jobs SET cancel_requested = 1 WHERE id = ?", (inner_job_id,))
        return real_transition(inner_job_id, expected, to, **fields)

    monkeypatch.setattr(jobs_module, "transition", transition)
    assert jobs.run_job(job_id) is True  # 不抛错
    job = job_of(client, job_id)
    assert (job["status"], job["cancel_requested"], job["stage"], job["result"]) == ("cancelled", True, None, None)
    assert [row["validation_status"] for row in calls(job_id)] == ["accepted"]
    assert suggestions(target["id"]) == [] and audits("compliance_suggestion_generated") == []
    assert job_audits("analysis_job_cancelled", job_id) == [{"job_id": job_id, "job_type": "compliance", "units_done": 1, "units_total": 1, "llm_calls": 1}]


def test_a_finished_job_cannot_be_cancelled(client):
    target = pick(client, "雷电冲击试验")
    job_id = create(client, target).json()["id"]
    assert jobs.run_job(job_id) is True
    refused = client.post(f"/api/analysis/jobs/{job_id}/cancel")
    assert (refused.status_code, refused.json()["detail"]) == (409, "任务已结束，无法取消")
    assert job_audits("analysis_job_cancelled", job_id) == []


# ---------- 被别的实例标走、重启 ----------


def test_a_job_marked_interrupted_while_the_model_is_generating_stops_at_the_next_checkpoint(client, monkeypatch, caplog):
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    gate = threading.Event()
    fake = use_model(monkeypatch, gate=gate)
    job_id = create(client, target).json()["id"]
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"), run_in_background(job_id, gate) as outcome:
        wait_until(lambda: len(fake.calls) == 1)
        assert jobs.recover_interrupted_jobs() == [job_id]  # 模拟另一个后端进程启动
        gate.set()
    assert outcome == {"returned": True}  # run_job 正常返回，不抛错
    job = job_of(client, job_id)
    assert (job["status"], job["stage"], job["error_code"], job["error"], job["cancel_requested"]) == ("interrupted", None, "service_restarted", jobs.RESTARTED_MESSAGE, False)
    assert len(fake.calls) == 1 and calls(job_id) == []  # 被标走之后返回的那次调用一行都不写
    assert suggestions(target["id"]) == [] and audits("compliance_suggestion_generated") == []
    assert job_audits("analysis_job_failed", job_id) == [] and job_audits("analysis_job_cancelled", job_id) == []
    assert job_audits("analysis_job_interrupted", job_id) == [{"job_id": job_id, "reason": "service_restarted"}]
    assert [record.getMessage() for record in caplog.records if record.name == "uvicorn.error"] == [f"任务 {job_id} 已被别的实例结束或移走，本实例停止处理它"]


def test_a_job_marked_interrupted_before_the_commit_rolls_the_suggestion_back(client, monkeypatch):
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    job_id = create(client, target).json()["id"]
    real_transition = jobs_module.transition

    def transition(inner_job_id: str, expected: str, to: str, **fields) -> None:
        if to == "validating":
            jobs.recover_interrupted_jobs()  # 模型调用已经返回，提交之前被另一个实例标走
        return real_transition(inner_job_id, expected, to, **fields)

    monkeypatch.setattr(jobs_module, "transition", transition)
    assert jobs.run_job(job_id) is True  # 不抛错
    job = job_of(client, job_id)
    assert (job["status"], job["result"], job["error_code"], job["stage"]) == ("interrupted", None, "service_restarted", None)
    assert [row["validation_status"] for row in calls(job_id)] == ["accepted"] and suggestions(target["id"]) == []
    assert job_audits("analysis_job_failed", job_id) == [] and job_audits("analysis_job_cancelled", job_id) == []


def test_startup_marks_leftover_compliance_and_rerank_jobs_interrupted(client):
    target = pick(client, "雷电冲击试验")
    # 任务的 requirement_id 有外键：必须是真实存在的需求
    leftover = {
        "running": insert_job("compliance", "running", requirement_id=target["id"], inputs={"rerank": True}),
        "queued": insert_job("rerank", "queued", inputs={"query": "试验", "mode": "hybrid", "limit": 10, "candidate_ids": []}),
    }
    finished = insert_job("compliance", "needs_review", requirement_id=target["id"])
    finished_row = rows("SELECT * FROM analysis_jobs WHERE id = ?", (finished,))[0]
    with TestClient(app) as restarted:  # 服务重启：先恢复遗留任务，然后才启动工作线程
        for job_id in leftover.values():
            job = restarted.get(f"/api/analysis/jobs/{job_id}").json()
            assert (job["status"], job["error_code"], job["error"], job["stage"], job["finished_at"] is not None) == ("interrupted", "service_restarted", jobs.RESTARTED_MESSAGE, None, True)
        assert restarted.get(f"/api/analysis/jobs/{finished}").json()["status"] == "needs_review"
    assert jobs.run_job(leftover["queued"]) is False  # 已中断的排队任务不会再被认领
    assert sorted(item["job_id"] for item in audits("analysis_job_interrupted")) == sorted(leftover.values())
    assert rows("SELECT * FROM analysis_jobs WHERE id = ?", (finished,))[0] == finished_row  # 已完成的任务一行都没动


def test_an_interrupted_job_lets_a_new_request_create_a_new_job(client):
    target = pick(client, "雷电冲击试验")
    old = insert_job("compliance", "running", requirement_id=target["id"], inputs={"rerank": False})
    assert jobs.recover_interrupted_jobs() == [old]
    fresh = create(client, target, rerank=False)
    assert fresh.status_code == 201 and fresh.json()["id"] != old


# ---------- 专用工作线程 ----------


def test_zero_workers_start_no_thread_at_all(monkeypatch):
    monkeypatch.setenv(jobs.WORKERS_VARIABLE, "0")
    jobs.start_workers()()
    assert [thread.name for thread in threading.enumerate() if thread.name.startswith(("analysis-worker-", "compliance-worker-"))] == []


def test_a_dedicated_thread_runs_compliance_jobs_while_the_extraction_thread_is_busy(client, monkeypatch):
    """符合性与重排任务跑在自己的线程上：抽取线程被一次慢调用占住时，符合性任务照常完成。"""
    extraction_gate = threading.Event()

    def script(user: str) -> dict:
        if "[BLOCK " in user:
            extraction_gate.wait()  # 抽取调用卡住，占住抽取线程
            return api_script(user)
        return model()(user)

    fake = use_model(monkeypatch, script)
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    stop = start_one_worker(monkeypatch)
    try:
        extraction_id = client.post("/api/analysis/jobs", json={"document_id": add_document(), "mode": "hybrid"}).json()["id"]
        wait_until(lambda: any("[BLOCK " in call for call in fake.calls))  # 抽取线程已经认领任务并卡在模型调用上
        compliance_id = create(client, target, rerank=True).json()["id"]
        wait_until(lambda: job_of(client, compliance_id)["status"] in jobs.TERMINAL)  # 抽取还没返回，符合性任务已经跑完
        assert (job_of(client, compliance_id)["status"], job_of(client, extraction_id)["status"]) == ("needs_review", "running")
        assert len(fake.calls) == 3  # 抽取一次（在途）、重排一次、建议一次
        assert sorted(thread.name for thread in threading.enumerate() if thread.name.startswith("compliance-worker-")) == ["compliance-worker-1"]
        assert sorted(thread.name for thread in threading.enumerate() if thread.name.startswith("analysis-worker-")) == ["analysis-worker-1"]
        extraction_gate.set()
        wait_until(lambda: job_of(client, extraction_id)["status"] in jobs.TERMINAL)  # 放行之后抽取线程把自己的任务跑完
    finally:
        extraction_gate.set()
        stop()
    assert job_of(client, extraction_id)["status"] == "needs_review"
    assert compliance_threads() == []  # 停止函数结束了它


def test_stopping_the_workers_does_not_wait_for_the_model_call_in_flight(client, monkeypatch, caplog):
    """服务关停：停止函数很快就返回，不等在途的模型调用；任务保持进行中，不记失败也不记取消，下次启动时被标成已中断。"""
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    gate = threading.Event()
    fake = use_model(monkeypatch, gate=gate)
    call_threads: list[threading.Thread] = []
    real_complete = fake.complete

    def complete(messages, response_model=None):
        call_threads.append(threading.current_thread())
        return real_complete(messages, response_model)

    monkeypatch.setattr(fake, "complete", complete)
    job_id = create(client, target).json()["id"]
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    stop = start_one_worker(monkeypatch)
    try:
        wait_until(lambda: len(fake.calls) == 1)  # 工作线程认领了任务，模型卡在生成建议上
        started = time.monotonic()
        stop()
        assert time.monotonic() - started < jobs.STOP_TIMEOUT_SECONDS / 2  # 在途的调用还没返回，停止函数就已经返回了
        assert compliance_threads() == []
        job = job_of(client, job_id)
        assert (job["status"], job["stage"], job["attempt"], job["cancel_requested"], job["error_code"], job["finished_at"]) == ("running", "suggesting", 1, False, None, None)
        assert [(thread.name, thread.daemon) for thread in call_threads] == [("compliance-call-0", True)]  # 调用跑在守护线程上：解释器退出不会等它
        assert [record.getMessage() for record in caplog.records if record.name == "uvicorn.error"] == [f"服务关停，任务 {job_id} 没有跑完：下次启动时会被标成已中断"]
        assert job_audits("analysis_job_failed", job_id) == [] and job_audits("analysis_job_cancelled", job_id) == []
        assert jobs.recover_interrupted_jobs() == [job_id]  # 下次启动
    finally:
        gate.set()
        stop()
    for thread in call_threads:
        thread.join(10)
    assert not any(thread.is_alive() for thread in call_threads) and calls(job_id) == [] and suggestions(target["id"]) == []  # 被放弃的那次调用返回之后什么都不写


# ---------- 检索页的重排 ----------

SEARCH = {"query": "试验", "mode": "hybrid", "limit": 5}


def test_searching_with_rerank_returns_the_plain_result_at_once_and_the_reranked_order_in_the_job(client):
    plain = client.post("/api/search", json=SEARCH)
    assert plain.status_code == 200 and set(plain.json()) == {"items", "query", "mode", "warning", "embedding"}
    found = [item["requirement"]["id"] for item in plain.json()["items"]]
    assert len(found) == SEARCH["limit"]
    rerank = client.post("/api/search", json={**SEARCH, "rerank": True})
    assert rerank.status_code == 202 and set(rerank.json()) == {"embedding", "items", "job_id", "mode", "query", "warning"}
    assert {key: rerank.json()[key] for key in ("items", "query", "mode", "warning", "embedding")} == plain.json()  # 未重排的结果照常返回，只多了一个任务 id
    job_id = rerank.json()["job_id"]
    assert (job_of(client, job_id)["status"], job_of(client, job_id)["job_type"], job_of(client, job_id)["units_total"]) == ("queued", "rerank", 1)
    assert created_jobs("rerank") == [{"job_id": job_id, "job_type": "rerank", "mode": "llm", "document_id": None, "requirement_id": None, "retry_of_job_id": None, "model": "fake-model"}]
    assert jobs.run_job(job_id) is True
    job = job_of(client, job_id)
    assert (job["status"], job["units_total"], job["llm_calls"], job["document_id"], job["requirement_id"], job["prompt_version"]) == ("needs_review", 1, 1, None, None, "rerank-v1")
    assert job["result"] == {
        "items": [{"requirement_id": ref, "rerank_rank": rank, "applicable": True, "reason": "假模型：与需求相关"} for rank, ref in enumerate(reversed(found), start=1)],  # 假模型倒序：看得出重排生效
        "rerank_status": "applied", "rerank_error": None,
    }
    assert [(row["stage"], row["validation_status"], json.loads(row["context_json"])) for row in calls(job_id)] == [("rerank", "applied", {"requirement_id": None, "evidence_refs": [f"requirement:{ref}" for ref in found]})]
    assert audits("compliance_suggestion_generated") == [] and rows("SELECT COUNT(*) AS n FROM compliance_suggestions")[0]["n"] == 0  # 重排任务只写任务结果


def test_rerank_jobs_are_always_new_a_rejected_rerank_ends_the_job_and_a_failed_call_fails_it(client, monkeypatch):
    first = client.post("/api/search", json={**SEARCH, "rerank": True}).json()["job_id"]
    second = client.post("/api/search", json={**SEARCH, "rerank": True}).json()["job_id"]
    assert first != second and len(created_jobs("rerank")) == 2  # 不查重：每次检索都是一次新的重排
    use_model(monkeypatch, model(rerank_script=lambda user: {"items": [{"id": FORGED_EVIDENCE_ID}]}))
    assert jobs.run_job(first) is True
    job = job_of(client, first)
    assert (job["status"], job["llm_calls"], job["result"]) == ("needs_review", 1, {"items": [], "rerank_status": "rejected", "rerank_error": f"重排结果引用了候选之外的证据：{FORGED_EVIDENCE_ID}"})  # 调用成功，结果被确定性校验拒收
    assert [(row["stage"], row["validation_status"], row["rejected"]) for row in calls(first)] == [("rerank", "rejected", 1)]
    use_model(monkeypatch, model(rerank_script=failing))
    assert jobs.run_job(second) is True
    job = job_of(client, second)
    assert (job["status"], job["error_code"], job["error"], job["result"], job["llm_calls"]) == ("failed", "llm_call_failed", "重排调用失败：假模型：服务不可用", None, 1)


def test_a_rerank_job_whose_candidates_are_gone_ends_without_calling_the_model(client):
    fake = jobs_module.get_llm()
    gone, _ = jobs.create_rerank_job({"query": "试验", "mode": "hybrid", "limit": 5, "candidate_ids": [str(uuid.uuid4())]})  # 检索结果在任务开始之前就被删掉了
    assert jobs.run_job(gone["id"]) is True
    job = job_of(client, gone["id"])
    assert (job["status"], job["units_total"], job["units_done"], job["llm_calls"], job["result"]) == ("needs_review", 1, 0, 0, {"items": [], "rerank_status": "rejected", "rerank_error": "检索结果已不存在，没有可重排的候选"})
    assert fake.calls == [] and calls(gone["id"]) == []


def test_searching_with_rerank_needs_a_model_while_the_plain_search_does_not(client, monkeypatch):
    monkeypatch.setattr(jobs_module, "get_llm", lambda: None)
    refused = client.post("/api/search", json={**SEARCH, "rerank": True})
    assert (refused.status_code, refused.json()["detail"]) == (409, NOT_CONFIGURED_RERANK)
    assert created_jobs("rerank") == []
    assert client.post("/api/search", json=SEARCH).status_code == 200


# ---------- 阶段 ----------


def test_the_stage_follows_what_the_job_is_doing_and_is_never_made_up(client, monkeypatch):
    seen: list[str] = []
    real_set_stage = jobs_module.set_stage

    def set_stage(job_id: str, stage: str) -> None:
        seen.append(stage)
        return real_set_stage(job_id, stage)

    monkeypatch.setattr(jobs_module, "set_stage", set_stage)
    target, bare = pick(client, "雷电冲击试验"), pick(client, "充氮运输")
    assert jobs.run_job(create(client, bare).json()["id"]) is True and seen == ["retrieving"]  # 库里没有证据：不调用模型，也就没有后面的阶段
    seen.clear()
    add_evidence(client, target)
    with_rerank = create(client, target, rerank=True).json()["id"]
    assert jobs.run_job(with_rerank) is True and seen == ["retrieving", "reranking", "suggesting"]
    seen.clear()
    assert jobs.run_job(create(client, target).json()["id"]) is True and seen == ["retrieving", "suggesting"]
    seen.clear()
    rerank = client.post("/api/search", json={**SEARCH, "rerank": True}).json()["job_id"]
    assert jobs.run_job(rerank) is True and seen == ["reranking"]
    assert [job_of(client, job_id)["status"] for job_id in (with_rerank, rerank)] == ["needs_review", "needs_review"]
    with connect() as conn:  # 结束之后没有阶段
        assert [row["stage"] for row in conn.execute("SELECT stage FROM analysis_jobs WHERE job_type IN ('compliance', 'rerank')")] == [None] * 4


def test_the_stage_follows_the_job_type_when_a_job_is_claimed_or_enters_running_by_the_transition_table(client):
    target = pick(client, "雷电冲击试验")
    compliance_id = create(client, target).json()["id"]
    rerank_id = jobs.create_rerank_job({"query": "试验", "mode": "hybrid", "limit": 5, "candidate_ids": []})[0]["id"]
    assert (jobs.claim_job(compliance_id), jobs.claim_job(rerank_id)) == (True, True)
    assert (job_of(client, compliance_id)["stage"], job_of(client, rerank_id)["stage"]) == ("retrieving", "reranking")
    for job_type, first in (("compliance", "retrieving"), ("rerank", "reranking")):  # 不经认领、直接按转换表从排队进入进行中：阶段与认领时相同
        by_transition = insert_job(job_type, "queued", requirement_id=target["id"] if job_type == "compliance" else None)
        jobs.transition(by_transition, "queued", "running")
        assert job_of(client, by_transition)["stage"] == first
    with pytest.raises(RuntimeError, match="未知的任务阶段：思考中"):
        jobs.set_stage(rerank_id, "思考中")  # 编造的阶段写不进去
    with pytest.raises(RuntimeError, match="compliance 类任务没有 extracting 这个阶段"):
        jobs.set_stage(compliance_id, "extracting")
    with pytest.raises(RuntimeError, match="rerank 类任务没有 suggesting 这个阶段"):
        jobs.set_stage(rerank_id, "suggesting")
    jobs.transition(compliance_id, "running", "validating")  # 校验并写入：三类任务都是这个阶段
    assert job_of(client, compliance_id)["stage"] == "validating"
    # 更新阶段同时是检查点
    assert client.post(f"/api/analysis/jobs/{rerank_id}/cancel").status_code == 200  # 进行中的任务只置标记
    with pytest.raises(jobs.JobStopped) as stopped:
        jobs.set_stage(rerank_id, "reranking")
    assert stopped.value.reason == "cancelled" and job_of(client, rerank_id)["stage"] == "reranking"


# ---------- 预算、需求被删除、向量失败 ----------


def test_the_time_budget_stops_before_the_next_call(client, monkeypatch):
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    monkeypatch.setenv(jobs.MAX_MINUTES_VARIABLE, "30")
    gate = threading.Event()
    fake = use_model(monkeypatch, gate=gate)
    job_id = create(client, target, rerank=True).json()["id"]
    with run_in_background(job_id, gate):
        wait_until(lambda: len(fake.calls) == 1)  # 重排调用在途
        with transaction() as conn:  # 把任务的开始时间改到一小时以前
            conn.execute("UPDATE analysis_jobs SET started_at = ? WHERE id = ?", ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), job_id))
        gate.set()
    job = job_of(client, job_id)
    assert (job["status"], job["error_code"]) == ("failed", "time_budget_exceeded")
    assert job["error"] == f"任务总时长达上限 30 分钟（{jobs.MAX_MINUTES_VARIABLE}），在第 2 次调用之前停止，未继续调用模型。"
    assert len(fake.calls) == 1 and [(row["stage"], row["validation_status"]) for row in calls(job_id)] == [("rerank", "applied")]
    assert suggestions(target["id"]) == []


def test_the_input_token_budget_is_checked_before_the_suggestion_call(client, monkeypatch):
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    monkeypatch.setenv(jobs.MAX_INPUT_TOKENS_VARIABLE, "100")  # 假模型每次调用报告 120 个输入 token
    job_id = create(client, target, rerank=True).json()["id"]
    assert jobs.run_job(job_id) is True
    job = job_of(client, job_id)
    assert (job["status"], job["error_code"], job["llm_calls"], job["units_done"], job["prompt_tokens"]) == ("failed", "input_budget_exceeded", 1, 1, 120)
    assert job["error"] == f"累计输入 token 已达上限 100（{jobs.MAX_INPUT_TOKENS_VARIABLE}），在第 2 次调用之前停止，未继续调用模型。"
    assert [(row["stage"], row["validation_status"]) for row in calls(job_id)] == [("rerank", "applied")] and suggestions(target["id"]) == []


def test_an_embedding_failure_fails_the_job_before_anything_is_written(client, monkeypatch):
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    fake = jobs_module.get_llm()

    def broken(self, texts):
        raise httpx.ConnectError("向量服务连不上")

    monkeypatch.setattr(LocalHashEmbedding, "embed", broken)
    job_id = create(client, target, rerank=True).json()["id"]
    assert jobs.run_job(job_id) is True
    job = job_of(client, job_id)
    assert (job["status"], job["error_code"], job["error"], job["llm_calls"]) == ("failed", "embedding_unavailable", "向量计算失败，未写入任何数据：ConnectError", 0)
    assert fake.calls == [] and calls(job_id) == [] and suggestions(target["id"]) == []


def test_deleting_the_requirement_removes_its_job_and_nothing_is_written(client, monkeypatch):
    """任务的 requirement_id 带外键（随需求级联删除）：需求没了，任务行也没了，检查点以 missing 停下。"""
    target = pick(client, "雷电冲击试验")
    add_evidence(client, target)
    queued = create(client, target).json()["id"]

    def deleting(user: str) -> dict:  # 模型生成建议期间需求被删除
        with transaction() as conn:
            conn.execute("DELETE FROM requirements WHERE id = ?", (target["id"],))
        return fake_compliance(user)

    use_model(monkeypatch, model(compliance_script=deleting))
    running = create(client, target).json()["id"]
    assert jobs.run_job(running) is True  # 不抛错
    assert client.get(f"/api/analysis/jobs/{running}").json() == {"detail": "分析任务不存在"} and calls(running) == []
    assert audits("compliance_suggestion_generated") == []
    with transaction() as conn:
        conn.execute("DELETE FROM requirements WHERE id = ?", (target["id"],))
    assert client.get(f"/api/analysis/jobs/{queued}").status_code == 404 and jobs.run_job(queued) is False
