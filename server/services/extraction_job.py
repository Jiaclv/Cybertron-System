"""抽取任务的执行流程：预检预算、并发调用模型、按文档顺序落库、取消与状态检查，最后校验并提交。

本模块不捕获 JobStopped，也不调用 settle_stopped 或 fail_job：所有会让任务停下的情况都以 JobStopped、AnalysisError 或其它异常
冒出，由 jobs.run_job 统一收尾。这里不自己把任务转成 cancelled 或 failed。

模型调用期间不持有任何数据库连接；每次落库都是新开连接的短事务。
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Callable

from .. import jobs
from ..db import connect, list_blocks, now, transaction
from ..llm import LLMError, LLMResponse
from ..taxonomy import TAXONOMY_VERSION
from .extraction_runs import blocks_from_rows, commit_extraction, plan_extraction
from .llm_extraction import PROMPT_VERSION, Unit, UnitOutcome, judge_unit, unit_input_hash

_RUN_COLUMNS = (
    "id, job_id, stage, unit_index, block_ids_json, input_hash, provider, model, prompt_version, taxonomy_version, reasoning_effort, "
    "output_text, validation_status, accepted, rejected, prompt_tokens, completion_tokens, elapsed_ms, error, created_at, context_json"
)
ANALYSIS_RUN_INSERT = f"INSERT INTO analysis_runs({_RUN_COLUMNS}) VALUES({','.join('?' * len(_RUN_COLUMNS.split(',')))})"
# 任务行已不存在，或状态已被别的实例改走：在途调用返回的结果不写。
_ABANDONED = ("missing", "taken_over")
# 等在途调用时分段的长度（秒）：服务要关停时，工作线程最多这么久之后就会发现，不必等调用返回。
STOP_POLL_SECONDS = 0.1


def run_extraction_job(job: dict, should_stop: Callable[[], bool] | None = None) -> None:
    """执行一个已认领的抽取任务（见 jobs.run_job）。让任务停下的情况都以异常冒出，由 run_job 收尾。

    should_stop() 成立表示服务正在关停：不再提交新的单元调用，也不等在途的调用，任务保持进行中。
    """
    job_id, mode = job["id"], job["mode"]
    llm, limits = None, None
    if mode in jobs.NEEDS_MODEL:
        try:
            llm = jobs.get_llm()
        except LLMError as exc:
            raise jobs.AnalysisError("llm_configuration_invalid", f"模型或任务配置有误：{exc}") from exc
        if llm is None:  # 防御性检查：正常在创建任务时已经拦下
            raise jobs.AnalysisError("llm_not_configured", jobs.NOT_CONFIGURED_JOB)
        limits = jobs.job_limits()
    with connect() as conn:
        document = conn.execute("SELECT parser_version, name FROM documents WHERE id = ?", (job["document_id"],)).fetchone()
        rows = list_blocks(conn, job["document_id"])
    if document is None:  # 文档已被删除，任务行随之级联删除
        raise jobs.JobStopped("missing")
    if not rows:
        raise jobs.AnalysisError("no_blocks", jobs.NO_BLOCKS_LEGACY)
    if mode == "rules":
        jobs.transition(job_id, "running", "validating")  # 规则任务没有模型调用阶段
    runner = ExtractionJobRunner(job_id, llm, limits, should_stop)
    plan = plan_extraction(blocks_from_rows(rows), job["document_id"], mode, llm, document["parser_version"], job=runner, document_name=document["name"])
    commit_extraction(plan, job=runner)


class _Call(threading.Thread):
    """一次单元调用的线程。守护线程：服务关停时进程不必等在途的模型调用返回，解释器退出也不会被它拦住。"""

    def __init__(self, unit: Unit, call: Callable[[Unit], LLMResponse]) -> None:
        super().__init__(name=f"analysis-unit_{unit.index}", daemon=True)
        self.unit, self._call = unit, call
        self.response: LLMResponse | None = None
        self.error: Exception | None = None

    def run(self) -> None:
        try:
            self.response = self._call(self.unit)
        except Exception as exc:  # noqa: BLE001 - 原样交给提交它的线程重新抛出
            self.error = exc

    def result(self) -> LLMResponse:
        """调用已经返回之后取结果；调用抛出的异常在这里重新抛出。"""
        self.join()
        if self.error is not None:
            raise self.error
        if self.response is None:  # 调用线程没有留下结果就被结束了
            raise RuntimeError("单元调用没有返回结果")
        return self.response


class ExtractionJobRunner:
    """传给 plan_extraction / commit_extraction 的运行器：run_units 负责调用阶段，guard_commit 与 finish 在提交事务里把关。"""

    def __init__(self, job_id: str, llm, limits: jobs.JobLimits | None, should_stop: Callable[[], bool] | None = None) -> None:
        self.job_id, self.llm, self.limits = job_id, llm, limits
        self.should_stop = should_stop or (lambda: False)

    # ---------- 提交阶段 ----------

    def guard_commit(self, conn) -> None:
        """在提交事务的开头按判定表检查（预期 validating）。不是 ok 就抛 JobStopped，整个事务回滚。"""
        jobs.guard(conn, self.job_id, "validating")

    def finish(self, conn, run_id: str, summary: dict) -> None:
        """在提交事务的末尾把任务置为待评审。与 guard_commit 在同一个写事务里，中间不会有别的写者。"""
        jobs.transition_in(conn, self.job_id, "validating", "needs_review", run_id=run_id, result_json=json.dumps(summary, ensure_ascii=False), finished_at=now())

    # ---------- 调用阶段 ----------

    def run_units(self, units: list[Unit], call: Callable[[Unit], LLMResponse]) -> list[UnitOutcome]:
        """并发调用各个单元，按文档顺序把结果写进 analysis_runs，返回与 units 一一对应的判定结果。

        每个单元调用跑在自己的守护线程上。服务关停（should_stop() 成立）时不再提交新的单元，也不等在途的调用。
        """
        limits, job_id, should_stop = self.limits, self.job_id, self.should_stop
        if not units:  # 正常在创建任务时已经拦下
            raise jobs.AnalysisError("no_blocks", jobs.NO_BLOCKS_TEXT)
        if len(units) > limits.max_calls:
            raise jobs.AnalysisError("call_budget_exceeded", f"文档共 {len(units)} 个单元，超过单个任务的调用上限 {limits.max_calls}（{jobs.MAX_CALLS_VARIABLE}），未调用模型。请调大上限后重试。")
        collected: dict[int, UnitOutcome] = {}  # 已返回的结果，按单元序号
        unwritten: dict[int, UnitOutcome] = {}  # 已返回但还没写进 analysis_runs 的
        pending: dict[_Call, Unit] = {}  # 在途的调用，先提交的排在前面
        position = next_index = prompt_tokens = 0  # position：下一个待提交的单元；prompt_tokens：已返回调用报告的输入 token 累计
        halt: str | None = None  # 不再提交新单元的缘故：cancelled / missing / taken_over / budget
        budget_error: jobs.AnalysisError | None = None
        first_failure: tuple[int, str] | None = None  # 序号最小的失败单元：(序号, 原因)
        while True:
            # 滑动窗口：每次只补一个，窗口满了先等最早的那个返回。
            while halt is None and first_failure is None and position < len(units) and len(pending) < limits.concurrency:
                if should_stop():
                    raise jobs.JobStopped("shutdown")  # 服务关停：不再提交新的单元调用
                try:
                    started_at = jobs.checkpoint(job_id, "running")
                except jobs.JobStopped as exc:
                    halt = exc.reason
                    break
                budget_error = self._budget_error(started_at, prompt_tokens, position + 1)
                if budget_error is not None:
                    halt = "budget"
                    break
                submitted = _Call(units[position], call)
                submitted.start()
                pending[submitted] = units[position]
                position += 1
            if not pending:
                break
            in_flight, unit = next(iter(pending.items()))
            del pending[in_flight]
            while in_flight.is_alive():
                in_flight.join(STOP_POLL_SECONDS)  # 分段等：服务要关停时能及时停下，不等在途的调用
                if should_stop():
                    raise jobs.JobStopped("shutdown")
            try:
                outcome = judge_unit(unit, in_flight.result())
            except LLMError as exc:
                outcome = UnitOutcome.failed(unit, exc)
                if first_failure is None or unit.index < first_failure[0]:
                    first_failure = (unit.index, str(exc))
            prompt_tokens += outcome.prompt_tokens  # 失败的调用也可能已经计费：服务端报告过的用量照实累加
            collected[unit.index] = outcome
            if halt not in _ABANDONED:
                unwritten[unit.index] = outcome
                next_index = self._write_ready(unwritten, next_index)
        # 走到这里在途的调用都已返回，结果也都写完了。
        if halt in _ABANDONED:  # 任务已被删掉或被标走：什么都不写，直接停。
            raise jobs.JobStopped(halt)
        if halt is None and first_failure is not None:
            # 有单元调用失败，后面不再有提交之前的检查点：收尾之前再过一次。等在途调用返回的这段时间里用户可能已经
            # 请求了取消（先取消、后调用失败时也没有别的检查点能看到它）：检查点说 cancelled 就按取消收尾。
            try:
                jobs.checkpoint(job_id, "running")
            except jobs.JobStopped as exc:
                halt = exc.reason
                if halt in _ABANDONED:
                    raise
        if halt == "cancelled":
            # 检查点看到取消：在途的调用照常等它返回并记录，然后以 cancelled 收尾。是用户取消了任务，哪怕其中有调用失败。
            raise jobs.JobStopped("cancelled")
        if first_failure is not None:
            # 先把已返回的结果按顺序写完（上面每一轮都写了），再报失败；N 取序号最小的失败单元。
            raise jobs.AnalysisError("llm_call_failed", jobs.clip(f"第 {first_failure[0] + 1} 个单元调用失败：{first_failure[1]}", jobs.ERROR_LIMIT))
        if budget_error is not None:
            raise budget_error
        jobs.transition(job_id, "running", "validating")  # 自带检查点：此时发现被取消或被标走同样抛 JobStopped
        return [collected[index] for index in range(len(units))]

    def _budget_error(self, started_at: str | None, prompt_tokens: int, next_unit: int) -> jobs.AnalysisError | None:
        """提交下一个单元之前查两项预算。超限后不再提交，已经在途的调用等它返回并照实记录。"""
        limits = self.limits
        try:
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(started_at)).total_seconds()
        except (TypeError, ValueError):
            elapsed = 0.0
        if elapsed >= limits.max_minutes * 60:
            return jobs.AnalysisError("time_budget_exceeded", f"任务总时长达上限 {limits.max_minutes:g} 分钟（{jobs.MAX_MINUTES_VARIABLE}），在第 {next_unit} 个单元之前停止，未继续调用模型。")
        if prompt_tokens >= limits.max_input_tokens:
            return jobs.AnalysisError("input_budget_exceeded", f"累计输入 token 已达上限 {limits.max_input_tokens}（{jobs.MAX_INPUT_TOKENS_VARIABLE}），在第 {next_unit} 个单元之前停止，未继续调用模型。")
        return None

    def _write_ready(self, unwritten: dict[int, UnitOutcome], next_index: int) -> int:
        """只有 next_index 的结果到了才写，并把连续已到的一口气写掉：analysis_runs 的行序是文档序，不是完成序。"""
        while next_index in unwritten:
            end = next_index + 1
            while end in unwritten:
                end += 1
            self._record([unwritten.pop(index) for index in range(next_index, end)])
            next_index = end
        return next_index

    def _record(self, batch: list[UnitOutcome]) -> None:
        """一个短事务：写这批单元的调用记录，并累加任务上的计数。状态仍是 running 才写，不看 cancel_requested。"""
        timestamp = now()
        calls = len(batch)
        prompt, completion = (sum(getattr(outcome, name) for outcome in batch) for name in ("prompt_tokens", "completion_tokens"))
        with transaction() as conn:
            jobs.check_state(conn, self.job_id, "running")
            conn.executemany(ANALYSIS_RUN_INSERT, [self._run_values(outcome, timestamp) for outcome in batch])
            changed = conn.execute(
                "UPDATE analysis_jobs SET units_done = units_done + ?, llm_calls = llm_calls + ?, prompt_tokens = prompt_tokens + ?, completion_tokens = completion_tokens + ? WHERE id = ? AND status = 'running'",
                (calls, calls, prompt, completion, self.job_id),
            ).rowcount
            if changed != 1:  # 同一个写事务里刚确认过状态：走不到这里
                raise RuntimeError(f"任务 {self.job_id} 的调用计数没有更新")

    def _run_values(self, outcome: UnitOutcome, timestamp: str) -> tuple:
        llm = self.llm
        failed = outcome.error is not None
        return (
            str(uuid.uuid4()), self.job_id, "extraction", outcome.unit.index, json.dumps(list(outcome.unit.blocks), ensure_ascii=False),
            unit_input_hash(outcome.unit, llm), llm.provider, llm.model, PROMPT_VERSION, TAXONOMY_VERSION, getattr(llm, "reasoning_effort", None),
            outcome.content, "error" if failed else "ok", len(outcome.accepted), len(outcome.rejected),
            outcome.prompt_tokens, outcome.completion_tokens, outcome.elapsed_ms, jobs.clip(str(outcome.error), jobs.ERROR_LIMIT) if failed else None, timestamp,
            json.dumps(outcome.unit.context_summary(), ensure_ascii=False),  # 标题路径、承接上文的块 ID 和字数；不存正文
        )
