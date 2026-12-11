"""符合性建议任务与检索重排任务的执行流程：预算、取消与状态检查、每次调用一行调用记录，最后校验并提交。

写法对照 extraction_job。本模块不捕获 JobStopped，也不调用 settle_stopped 或 fail_job：所有会让任务停下的情况都以 JobStopped、
AnalysisError 或其它异常冒出，由 jobs.run_job 统一收尾。这里不自己把任务转成 cancelled 或 failed。

模型调用期间不持有任何数据库连接；每次落库都是新开连接的短事务。模型调用跑在自己的守护线程上，服务关停时不等在途的调用。
符合性任务不改需求行：只有最后那个事务写一条建议（被门 C 拒收的也写）和一条审计。重排任务成功时只写任务结果。
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Callable

import httpx

from .. import jobs
from ..db import connect, get_requirement, now, transaction
from ..llm.base import LLMError, LLMResponse
from . import compliance
from .extraction_job import STOP_POLL_SECONDS, ANALYSIS_RUN_INSERT

_STAGE_LABELS = {"rerank": "重排", "compliance": "符合性建议"}
_PROMPT_VERSIONS = {"rerank": compliance.RERANK_PROMPT_VERSION, "compliance": compliance.COMPLIANCE_PROMPT_VERSION}
_OUTPUT_MODELS = {"rerank": compliance.RerankOutput, "compliance": compliance.ComplianceOutput}


def _model(not_configured_message: str):
    """任务要用的模型，只经 jobs.get_llm 取。没有模型是 llm_not_configured，配置有问题是 llm_configuration_invalid（正常在创建任务时已经拦下）。"""
    try:
        llm = jobs.get_llm()
    except LLMError as exc:
        raise jobs.AnalysisError("llm_configuration_invalid", f"模型或任务配置有误：{exc}") from exc
    if llm is None:
        raise jobs.AnalysisError("llm_not_configured", not_configured_message)
    return llm


class _Call(threading.Thread):
    """一次模型调用的线程（写法同 extraction_job._Call，但线程名由调用方给：测试靠线程名区分抽取调用与这里的调用）。

    守护线程：服务关停时进程不必等在途的模型调用返回，解释器退出也不会被它拦住。
    """

    def __init__(self, name: str, call: Callable[[], LLMResponse]) -> None:
        super().__init__(name=name, daemon=True)
        self._call = call
        self.response: LLMResponse | None = None
        self.error: Exception | None = None

    def run(self) -> None:
        try:
            self.response = self._call()
        except Exception as exc:  # noqa: BLE001 - 原样交给提交它的线程重新抛出
            self.error = exc

    def result(self) -> LLMResponse:
        """调用已经返回之后取结果；调用抛出的异常在这里重新抛出。"""
        self.join()
        if self.error is not None:
            raise self.error
        if self.response is None:  # 调用线程没有留下结果就被结束了
            raise RuntimeError("模型调用没有返回结果")
        return self.response


class _Runner:
    """一个任务里的模型调用与调用记录：每次调用之前过检查点与预算，调用返回后由调用方校验并记一行 analysis_runs。"""

    def __init__(self, job: dict, llm, should_stop: Callable[[], bool] | None) -> None:
        self.job_id, self.llm = job["id"], llm
        self.limits = jobs.job_limits()
        self.should_stop = should_stop or (lambda: False)
        self.prompt_tokens = 0  # 已返回调用报告的输入 token 累计

    def call(self, stage: str, unit_index: int, messages: list[dict], context: dict) -> LLMResponse:
        """调用模型并等它返回；成功的调用由调用方校验之后再记记录（record）。

        每次调用之前：服务要关停就停，过检查点（取消、被接管、任务消失都在这里停下），查时长预算。等待时分段 join：服务要关停时
        能及时停下，不等在途的调用；关停之后返回的结果不记录。调用失败：先记录这次调用，再过一次检查点（取消优先），
        最后以 llm_call_failed 失败。
        """
        if self.should_stop():
            raise jobs.JobStopped("shutdown")
        started_at = jobs.checkpoint(self.job_id, "running")
        budget_error = self._budget_error(started_at, unit_index + 1)
        if budget_error is not None:
            raise budget_error
        model = _OUTPUT_MODELS[stage]
        thread_name = "rerank-call-0" if stage == "rerank" else f"compliance-call-{unit_index}"
        submitted = _Call(thread_name, lambda: self.llm.complete(messages, model))
        submitted.start()
        while submitted.is_alive():
            submitted.join(STOP_POLL_SECONDS)
            if self.should_stop():
                raise jobs.JobStopped("shutdown")
        try:
            response = submitted.result()
        except LLMError as exc:
            self._record(stage, unit_index, messages, context, "error", output_text=None, error=jobs.clip(str(exc), jobs.ERROR_LIMIT), prompt_tokens=exc.prompt_tokens, completion_tokens=exc.completion_tokens, elapsed_ms=0)
            jobs.checkpoint(self.job_id, "running")  # 等在途调用返回的这段时间里用户可能已经请求了取消：检查点说取消就按取消收尾
            raise jobs.AnalysisError("llm_call_failed", jobs.clip(f"{_STAGE_LABELS[stage]}调用失败：{exc}", jobs.ERROR_LIMIT)) from exc
        self.prompt_tokens += response.prompt_tokens
        return response

    def record(self, stage: str, unit_index: int, messages: list[dict], context: dict, response: LLMResponse, status: str, *, accepted: int = 0, rejected: int = 0, error: str | None = None) -> str:
        """一个短事务：写这次成功返回的调用的记录，并累加任务上的计数。状态仍是 running 才写，不看 cancel_requested。返回这一行的 id。"""
        return self._record(stage, unit_index, messages, context, status, output_text=jobs.redact(response.content), accepted=accepted, rejected=rejected, error=error, prompt_tokens=response.prompt_tokens, completion_tokens=response.completion_tokens, elapsed_ms=response.elapsed_ms)

    def _record(self, stage, unit_index, messages, context, status, *, output_text, accepted=0, rejected=0, error=None, prompt_tokens=0, completion_tokens=0, elapsed_ms=0) -> str:
        llm = self.llm
        run_id = str(uuid.uuid4())
        with transaction() as conn:
            jobs.check_state(conn, self.job_id, "running")
            conn.execute(ANALYSIS_RUN_INSERT, (
                run_id, self.job_id, stage, unit_index, "[]", compliance.call_input_hash(stage, messages, llm), llm.provider, llm.model,
                _PROMPT_VERSIONS[stage], None, getattr(llm, "reasoning_effort", None), output_text, status, accepted, rejected,
                prompt_tokens, completion_tokens, elapsed_ms, error, now(),
                json.dumps(context, ensure_ascii=False),  # 需求 id 和证据的引用；不存任何正文
            ))
            changed = conn.execute(
                "UPDATE analysis_jobs SET units_done = units_done + 1, llm_calls = llm_calls + 1, prompt_tokens = prompt_tokens + ?, completion_tokens = completion_tokens + ? WHERE id = ? AND status = 'running'",
                (prompt_tokens, completion_tokens, self.job_id),
            ).rowcount
            if changed != 1:  # 同一个写事务里刚确认过状态：走不到这里
                raise RuntimeError(f"任务 {self.job_id} 的调用计数没有更新")
        return run_id

    def _budget_error(self, started_at: str | None, next_call: int) -> jobs.AnalysisError | None:
        """提交下一次调用之前查两项预算：时长每次都查，输入 token 在第一笔调用返回之后才查。"""
        limits = self.limits
        try:
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(started_at)).total_seconds()
        except (TypeError, ValueError):
            elapsed = 0.0
        if elapsed >= limits.max_minutes * 60:
            return jobs.AnalysisError("time_budget_exceeded", f"任务总时长达上限 {limits.max_minutes:g} 分钟（{jobs.MAX_MINUTES_VARIABLE}），在第 {next_call} 次调用之前停止，未继续调用模型。")
        if self.prompt_tokens >= limits.max_input_tokens:
            return jobs.AnalysisError("input_budget_exceeded", f"累计输入 token 已达上限 {limits.max_input_tokens}（{jobs.MAX_INPUT_TOKENS_VARIABLE}），在第 {next_call} 次调用之前停止，未继续调用模型。")
        return None


def _refs(candidates: list[dict]) -> list[str]:
    return [candidate["ref"] for candidate in candidates]


def _context(requirement_id: str | None, candidates: list[dict]) -> dict:
    """写进调用记录的上下文：需求 id 和交给模型的证据引用。不带任何正文。"""
    return {"requirement_id": requirement_id, "evidence_refs": _refs(candidates)}


def run_compliance_job(job: dict, should_stop: Callable[[], bool] | None = None) -> None:
    """执行一个已认领的符合性建议任务（见 jobs.run_job）。让任务停下的情况都以异常冒出，由 run_job 收尾。

    阶段只用于显示：retrieving 检索证据；勾了重排并且有适用的证据时 reranking 调一次模型；suggesting 再调一次模型生成建议；
    最后 validating 复核并写入。没有适用的证据（或者一条候选都没有）时不调用模型，重排也不调用，直接生成一条"证据不足"的建议。

    需求被删除时它的符合性任务行随它级联删除（外键），检查点以 missing 停下、什么都不写；所以任务行还在，需求就一定还在。
    """
    job_id, requirement_id = job["id"], job["requirement_id"]
    llm = _model(jobs.NOT_CONFIGURED_COMPLIANCE)
    rerank = bool(jobs.job_inputs(job_id).get("rerank"))
    runner = _Runner(job, llm, should_stop)
    if runner.should_stop():
        raise jobs.JobStopped("shutdown")
    jobs.set_stage(job_id, "retrieving")  # 同时是检查点
    with connect() as conn:
        requirement = get_requirement(conn, requirement_id)
    try:
        with connect() as conn:
            retrieval = compliance.retrieve_evidence(conn, requirement)
    except (httpx.HTTPError, ValueError) as exc:  # 这时还没有写任何数据
        raise jobs.AnalysisError("embedding_unavailable", f"向量计算失败，未写入任何数据：{type(exc).__name__}") from exc
    candidates = retrieval["candidates"]
    rerank_status, rerank_error, output, errors = "skipped", None, None, []
    if any(candidate["applicable"] for candidate in candidates):
        if rerank:
            jobs.set_stage(job_id, "reranking")
            messages, context = compliance.rerank_messages(retrieval["query"], candidates), _context(requirement_id, candidates)
            response = runner.call("rerank", 0, messages, context)
            rerank_status, rerank_error, entries = compliance.validate_rerank(response.parsed, _refs(candidates))
            candidates = compliance.order_by_rerank(candidates, entries)  # 被拒收时 entries 就是融合顺序，名次和说明都为空
            # 调用记录写的是这次调用发给模型的内容：上下文用调用时的（重排之前的顺序），不用重排之后的
            runner.record("rerank", 0, messages, context, response, "applied" if rerank_status == "applied" else "rejected", accepted=int(rerank_status == "applied"), rejected=int(rerank_status == "rejected"), error=rerank_error)
        jobs.set_stage(job_id, "suggesting")
        messages, context = compliance.compliance_messages(requirement, candidates), _context(requirement_id, candidates)
        response = runner.call("compliance", 1 if rerank else 0, messages, context)
        output = response.parsed
        errors = compliance.gate_c(output, candidates)
        compliance_run = runner.record("compliance", 1 if rerank else 0, messages, context, response, "accepted" if not errors else "rejected", accepted=int(not errors), rejected=int(bool(errors)), error="；".join(errors) or None)
    jobs.transition(job_id, "running", "validating")  # 自带检查点：此时发现被取消或被标走同样抛 JobStopped
    with transaction() as conn:
        jobs.guard(conn, job_id, "validating")  # 模型调用期间需求被删除时任务行已随它级联删除：这里以 missing 停下，事务回滚
        if output is not None:
            # 复核用需求此刻的类别：模型调用期间需求的类别可能被改成日期敏感的类别，被引用的证据就不适用了
            requirement_now = get_requirement(conn, requirement_id)
            compliance.mark_expired_while_generating(conn, candidates, output.evidence_ids, compliance.today(), requirement_category=requirement_now["category"])
            final_errors = compliance.gate_c(output, candidates)  # 生成期间失效的引用在这里以 evidence_not_applicable 拒收
            if final_errors != errors:
                # 模型的输出没有变，是证据在生成期间失效了：这次调用的记录跟着复核的结论改，调用记录与建议的结论才对得上
                conn.execute("UPDATE analysis_runs SET validation_status = 'rejected', accepted = 0, rejected = 1, error = ? WHERE id = ?", ("；".join(final_errors), compliance_run))
            errors = final_errors
        timestamp = now()
        suggestion = compliance.build_suggestion(
            requirement_id, job_id, retrieval, candidates, output, errors, rerank_status=rerank_status, rerank_error=rerank_error,
            model=llm.model, reasoning_effort=getattr(llm, "reasoning_effort", None), timestamp=timestamp,
        )
        compliance.insert_suggestion(conn, suggestion)
        conn.execute(
            "INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(?,'compliance_suggestion_generated',?,?)",
            (requirement_id, json.dumps({"suggestion_id": suggestion["id"], "job_id": job_id, "status": suggestion["status"], "validation_status": suggestion["validation_status"], "model": llm.model if output is not None else None}, ensure_ascii=False), timestamp),
        )
        result = {"suggestion_id": suggestion["id"], "status": suggestion["status"], "validation_status": suggestion["validation_status"]}
        jobs.transition_in(conn, job_id, "validating", "needs_review", result_json=json.dumps(result, ensure_ascii=False), finished_at=timestamp)


def run_rerank_job(job: dict, should_stop: Callable[[], bool] | None = None) -> None:
    """执行一个已认领的检索重排任务（见 jobs.run_job）：对 /api/search 的结果调一次模型重排，结果只写进任务对象。

    任务成功时只写 result_json（items 是模型入榜的条目：requirement_id、rerank_rank、applicable、reason），不写任何业务数据、不写审计。
    重排被确定性校验拒收时 rerank_status 是 rejected，items 为空，调用照常成功结束；重排调用失败则任务以 llm_call_failed 失败。
    """
    job_id = job["id"]
    llm = _model(jobs.NOT_CONFIGURED_RERANK)
    runner = _Runner(job, llm, should_stop)
    inputs = jobs.job_inputs(job_id)
    jobs.set_stage(job_id, "reranking")  # 同时是检查点
    with connect() as conn:
        candidates = compliance.requirement_candidates(conn, inputs.get("candidate_ids") or [])
    result = {"items": [], "rerank_status": "rejected", "rerank_error": None}
    if candidates:
        messages = compliance.rerank_messages(str(inputs.get("query") or ""), candidates)
        response = runner.call("rerank", 0, messages, _context(None, candidates))
        rerank_status, rerank_error, entries = compliance.validate_rerank(response.parsed, _refs(candidates))
        runner.record("rerank", 0, messages, _context(None, candidates), response, "applied" if rerank_status == "applied" else "rejected", accepted=int(rerank_status == "applied"), rejected=int(rerank_status == "rejected"), error=rerank_error)
        # 只列模型入榜的条目：它漏掉的候选不列，前端按原顺序把它们排在后面。
        result = {
            "items": [{"requirement_id": entry["ref"][len(compliance.REQUIREMENT_REF):], "rerank_rank": entry["rerank_rank"], "applicable": entry["applicable"], "reason": entry["reason"]} for entry in entries if entry["rerank_rank"] is not None],
            "rerank_status": rerank_status, "rerank_error": rerank_error,
        }
    else:
        result["rerank_error"] = "检索结果已不存在，没有可重排的候选"
    jobs.transition(job_id, "running", "validating")  # 自带检查点
    with transaction() as conn:
        jobs.guard(conn, job_id, "validating")
        jobs.transition_in(conn, job_id, "validating", "needs_review", result_json=json.dumps(result, ensure_ascii=False), finished_at=now())
