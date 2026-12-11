"""持久化分析任务：状态机、检查点、任务的增查改、认领、取消、启动恢复和工作线程。

- 一个任务只会被跑一次：认领是一条带状态条件的 UPDATE，两个后端进程指向同一个库时也只有一个能认领到；
- 工作线程只在任务仍处于它预期的进行中状态时才转换或写入。发现任务已被别的实例结束或移走（典型情形是另一个后端进程
  启动时把它标成 interrupted）就停下：不转换、不写库、不写审计，也不向调用方抛错，然后继续处理后面的任务；
- 失败、取消、中断都只写任务行、已经返回的调用记录和审计，业务数据只在最后一个事务里写入。
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from typing import Callable, NamedTuple, Sequence

from .db import connect, list_blocks, now, transaction
from .llm import LLMError, LLMProvider, get_llm
from .sanitize import redact_secret
from .taxonomy import TAXONOMY_VERSION
from .services import llm_extraction
from .services.extraction import RULES_VERSION

logger = logging.getLogger("uvicorn.error")

ACTIVE = ("queued", "running", "validating")
TERMINAL = ("needs_review", "failed", "cancelled", "interrupted")
STATUSES = ACTIVE + TERMINAL
# 合法的状态转换只有这 11 对；其余一律是程序错误。
TRANSITIONS = frozenset({
    ("queued", "running"), ("queued", "cancelled"), ("queued", "interrupted"),
    ("running", "validating"), ("running", "failed"), ("running", "cancelled"), ("running", "interrupted"),
    ("validating", "needs_review"), ("validating", "failed"), ("validating", "cancelled"), ("validating", "interrupted"),
})
# stage 只用于显示：抽取任务进行中的两个状态各有固定的阶段，排队中和终态为空。
STAGES = {"running": "extracting", "validating": "validating"}
JOB_TYPE = "extraction"
NEEDS_MODEL = ("llm", "hybrid")
# 三类任务：抽取（按文档）、符合性建议（按需求）、检索重排（不属于任何文档或需求）。阶段只用于显示：转回 running 时取这类任务的第一个阶段。
JOB_TYPES = ("extraction", "compliance", "rerank")
FIRST_STAGE = {"extraction": "extracting", "compliance": "retrieving", "rerank": "reranking"}
JOB_STAGES = {"extraction": ("extracting",), "compliance": ("retrieving", "reranking", "suggesting"), "rerank": ("reranking",)}
# 另起一条工作线程跑符合性与重排任务：抽取线程被一个很慢的模型调用占住时，它们不必排队。线程名不以 analysis- 开头。
COMPLIANCE_WORKER_NAME = "compliance-worker-1"
COMPLIANCE_JOB_TYPES = ("compliance", "rerank")

MAX_CALLS_VARIABLE = "CYBERTRON_LLM_MAX_CALLS_PER_DOCUMENT"
MAX_INPUT_TOKENS_VARIABLE = "CYBERTRON_LLM_MAX_INPUT_TOKENS_PER_DOCUMENT"
MAX_MINUTES_VARIABLE = "CYBERTRON_LLM_JOB_MAX_MINUTES"
CONCURRENCY_VARIABLE = "CYBERTRON_LLM_CONCURRENCY"
WORKERS_VARIABLE = "CYBERTRON_JOB_WORKERS"

# 写给使用者的文案。接口层按 code 映射成 HTTP 状态，界面直接显示 message。
NOT_CONFIGURED_REQUEST = "LLM 未配置：请选择规则通道，或在 .env 中配置模型后重启"
NOT_CONFIGURED_JOB = "LLM 未配置：本次任务需要模型。请在 .env 中配置模型后重启，或显式选择规则通道重新发起。"
NOT_CONFIGURED_COMPLIANCE = "LLM 未配置：生成符合性建议需要模型，请在 .env 中配置模型后重启"
NOT_CONFIGURED_RERANK = "LLM 未配置：LLM 重排需要模型，请在 .env 中配置模型后重启"
NO_BLOCKS_LEGACY = "该文档由旧版本解析，没有块信息，请删除后重新上传"
NO_BLOCKS_TEXT = "该文档没有可送入模型的文本块（可能只有扫描页、页眉页脚）"
INVALID_RETRY_OF = "retry_of_job_id 必须指向同一文档上已结束的抽取任务"
JOB_FINISHED = "任务已结束，无法取消"
RESTARTED_MESSAGE = "服务重启时任务仍在进行中，未自动续跑；可以重试。"

# 工作线程的节奏：没有任务时在停止事件上等这么久；出错的任务暂缓这么久再重试；停止时最多等线程这么久，不等进行中的模型调用。
POLL_SECONDS = 0.5
DEFER_SECONDS = 30.0
STOP_TIMEOUT_SECONDS = 5.0
ERROR_LIMIT = 500
SUMMARY_LIMIT = 200
SUMMARY_KEYS = ("id", "job_type", "mode", "status", "cancel_requested", "units_done", "units_total", "error_code", "created_at")
_SECRET_VARIABLES = ("CYBERTRON_LLM_API_KEY", "CYBERTRON_EMBEDDING_API_KEY")
# 状态转换时可以顺带写入的列；其余各列只由建任务、认领和取消接口维护，不能借转换改动。
_TRANSITION_FIELDS = frozenset({"error_code", "error", "run_id", "result_json", "finished_at"})
_ACTIVE_CLAUSE = "status IN ('queued', 'running', 'validating')"
_RUNNING_CLAUSE = "status IN ('running', 'validating')"
# "当前任务在前"的排序。文档列表每行的 last_job 和文档详情里的 jobs 用的是同一条规则，所以两者总是同一个任务：
# 进行中的任务在前（其中最近创建的在前）；没有进行中的任务时，最近结束的那个在前。
# 只看最近创建的任务是不够的：同一文档上较早发起的模型任务还在调用时，后建并先结束的规则任务会把它从文档行和详情里盖住。
_CURRENT_FIRST = f"({_ACTIVE_CLAUSE}) DESC, CASE WHEN {_ACTIVE_CLAUSE} THEN created_at ELSE finished_at END DESC, rowid DESC"


class AnalysisError(Exception):
    """任务没法继续，或者请求不被接受。code 是给程序看的错误码，message 是给使用者看的中文说明。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class JobStopped(Exception):
    """工作线程内部的停止信号，只在 run_job 里被捕获。reason 是 cancelled、missing、taken_over、shutdown 之一。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SettlePending(Exception):
    """任务的收尾没有写成，带着要补做的收尾冒到工作线程。典型原因是数据库此刻被别的写者占着。

    任务已经被认领，不会再出现在排队里：工作线程必须记下它并补做同一个收尾，否则任务永远停在"进行中"。
    """

    def __init__(self, job_id: str, settle: Callable[[], None], error: BaseException) -> None:
        super().__init__(_describe(error))
        self.job_id, self.settle = job_id, settle


class JobLimits(NamedTuple):
    max_calls: int
    max_input_tokens: int
    max_minutes: float
    concurrency: int


# ---------- 配置 ----------


def _number(variable: str, default: str, cast: type, hint: str, valid: Callable[[float], bool]) -> float | int:
    """读取数值型配置，口径与模型配置相同：写错了抛 LLMError 并报出原值，绝不悄悄用默认值。"""
    raw = os.getenv(variable, default)
    try:
        value = cast(raw)
        if not valid(value):
            raise ValueError
        return value
    except ValueError:
        raise LLMError(f"{variable} 取值无效：{raw}（应为{hint}）") from None


def job_limits() -> JobLimits:
    """单个任务的预算与并发度。四个变量只在任务里读取，不影响模型适配器的配置签名。"""
    return JobLimits(
        _number(MAX_CALLS_VARIABLE, "500", int, "不小于 1 的整数", lambda value: value >= 1),
        _number(MAX_INPUT_TOKENS_VARIABLE, "200000", int, "不小于 1 的整数", lambda value: value >= 1),
        _number(MAX_MINUTES_VARIABLE, "240", float, "大于 0 的数字（分钟）", lambda value: value > 0 and math.isfinite(value)),
        _number(CONCURRENCY_VARIABLE, "1", int, "不小于 1 的整数", lambda value: value >= 1),
    )


def worker_count() -> int:
    """工作线程数：0 表示不启动线程，任务由调用方用 run_job 同步驱动。写错时抛 RuntimeError，服务不启动。"""
    raw = os.getenv(WORKERS_VARIABLE, "1")
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        raise RuntimeError(f"{WORKERS_VARIABLE} 取值无效：{raw}（应为不小于 0 的整数）")
    return value


def redact(text: str) -> str:
    """把两个密钥的非空值换成 ***：写进任务、审计和日志的文案都先经过这里。"""
    for variable in _SECRET_VARIABLES:
        secret = os.environ.get(variable)
        if secret:
            text = redact_secret(text, secret)
    return text


def clip(text: str, limit: int) -> str:
    """遮蔽密钥并截断。文本末尾若带着密钥的开头（截断把回显的密钥截成了半截，或服务端只回显了前几位），这段一并去掉。"""
    text = redact(text)[:limit]
    for variable in _SECRET_VARIABLES:
        secret = os.environ.get(variable) or ""
        for length in range(len(secret), 0, -1):
            if text.endswith(secret[:length]):
                text = text[:len(text) - length]
    return text


def _describe(exc: BaseException) -> str:
    """给日志和 internal_error 用的摘要：异常类型名加至多 200 字的说明，已遮蔽密钥。"""
    return f"{type(exc).__name__}: {clip(str(exc), SUMMARY_LIMIT)}"


# ---------- 任务对象 ----------


def _milliseconds(started_at: str, finished_at: str) -> int:
    try:
        return max(0, round((datetime.fromisoformat(finished_at) - datetime.fromisoformat(started_at)).total_seconds() * 1000))
    except ValueError:  # 时间戳写坏了也不让读取接口失败：耗时按 0 计
        return 0


def job_from_row(row: sqlite3.Row, timestamp: str | None = None) -> dict:
    item = dict(row)
    item.pop("input_json", None)  # 任务输入（重排选项、查询与候选）只给执行任务的工作线程用，不进任务对象
    item["cancel_requested"] = bool(item["cancel_requested"])
    result = json.loads(item.pop("result_json") or "{}")
    item["result"] = result or None
    # 耗时由服务端算：排队中为 0，进行中是当前时间减 started_at，结束后是起止时间差。
    item["elapsed_ms"] = _milliseconds(item["started_at"], item["finished_at"] or timestamp or now()) if item["started_at"] else 0
    return item


def job_summary(row: sqlite3.Row) -> dict:
    return {key: bool(row[key]) if key == "cancel_requested" else row[key] for key in SUMMARY_KEYS}


def job_input_hash(document_id: str, sha256: str, parser_version: str, blocks: Sequence, mode: str) -> str:
    """任务级输入哈希：文档、文件内容、解析器、全部块的 ID 与文本、模式、提示词、规则和标签集的版本，任何一项变了哈希就变。"""
    return llm_extraction.canonical_hash({
        "document_id": document_id, "sha256": sha256, "parser_version": parser_version,
        "blocks": [[block.block_id, block.text] for block in sorted(blocks, key=lambda block: block.index)],
        "mode": mode, "prompt_version": llm_extraction.PROMPT_VERSION, "rules_version": RULES_VERSION, "taxonomy_version": TAXONOMY_VERSION,
    })


def get_job(job_id: str) -> dict | None:
    with connect() as conn:
        row = _job_row(conn, job_id)
    return job_from_row(row) if row is not None else None


def latest_job_summaries(conn: sqlite3.Connection) -> dict[str, dict]:
    """每个文档"当前任务"的摘要，按文档 id 索引。当前任务的选取规则见 recent_jobs；每个文档只取一行。"""
    rows = conn.execute(f"SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY document_id ORDER BY {_CURRENT_FIRST}) AS position FROM analysis_jobs) WHERE position = 1").fetchall()
    return {row["document_id"]: job_summary(row) for row in rows}


def recent_jobs(conn: sqlite3.Connection, document_id: str, limit: int = 5) -> list[dict]:
    """某个文档最近的任务对象，第一个是当前任务，与文档列表里的 last_job 是同一个。

    排序：进行中的任务在前（其中最近创建的在前）；没有进行中的任务时，最近结束的那个在前，其余按结束时间新的在前。
    """
    rows = conn.execute(f"SELECT * FROM analysis_jobs WHERE document_id = ? ORDER BY {_CURRENT_FIRST} LIMIT ?", (document_id, limit)).fetchall()
    return [job_from_row(row) for row in rows]


def latest_requirement_job(conn: sqlite3.Connection, requirement_id: str) -> dict | None:
    """一条需求最近的符合性任务对象，没有则 None。选取规则与文档行的当前任务相同：进行中的在前，没有进行中的取最近结束的那个。"""
    row = conn.execute(f"SELECT * FROM analysis_jobs WHERE job_type = 'compliance' AND requirement_id = ? ORDER BY {_CURRENT_FIRST} LIMIT 1", (requirement_id,)).fetchone()
    return job_from_row(row) if row is not None else None


def job_inputs(job_id: str) -> dict:
    """一个任务的任务输入（input_json 列）：执行任务的工作线程用它拿到重排选项、查询与候选。任务不存在时是空对象。"""
    with connect() as conn:
        raw = conn.execute("SELECT input_json FROM analysis_jobs WHERE id = ?", (job_id,)).fetchone()
    return json.loads(raw["input_json"]) if raw is not None and raw["input_json"] else {}


# ---------- 判定表、检查点、状态转换 ----------


def _job_row(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,)).fetchone()


def classify(row: sqlite3.Row | None, expected: str) -> str:
    """判定表，顺序固定为 missing、taken_over、cancelled：已经请求取消、但随后被别的实例标成 interrupted 的任务按 taken_over 处理。"""
    if row is None:
        return "missing"
    if row["status"] != expected:
        return "taken_over"
    if row["cancel_requested"]:
        return "cancelled"
    return "ok"


def check_state(conn: sqlite3.Connection, job_id: str, expected: str) -> sqlite3.Row:
    """在已经打开的写事务里确认任务仍是 expected 状态，只拦 missing 和 taken_over。

    不看 cancel_requested：取消之后已经返回的调用结果仍要照实记录。
    """
    row = _job_row(conn, job_id)
    reason = classify(row, expected)
    if reason in ("missing", "taken_over"):
        raise JobStopped(reason)
    return row


def guard(conn: sqlite3.Connection, job_id: str, expected: str) -> sqlite3.Row:
    """在已经打开的写事务里按判定表检查任务；不是 ok 就抛 JobStopped，调用方的事务随之回滚。"""
    row = _job_row(conn, job_id)
    reason = classify(row, expected)
    if reason != "ok":
        raise JobStopped(reason)
    return row


def checkpoint(job_id: str, expected: str) -> str:
    """工作线程的检查点：任务已不是 expected 的状态、或已请求取消，就抛 JobStopped。返回任务行的 started_at，供时长预算使用。"""
    with transaction() as conn:
        return guard(conn, job_id, expected)["started_at"]


def transition_in(conn: sqlite3.Connection, job_id: str, expected: str, to: str, **fields) -> None:
    """在调用方已经打开的写事务里转换状态：先按判定表读，是 ok 才写，绝不先读后盲写。"""
    if (expected, to) not in TRANSITIONS:
        raise RuntimeError(f"非法的状态转换：{expected} → {to}")  # 只代表程序错误：在碰数据库之前抛
    if not set(fields) <= _TRANSITION_FIELDS:
        raise RuntimeError(f"任务 {job_id} 的状态更新带了不能写的列：{sorted(set(fields) - _TRANSITION_FIELDS)}")
    row = guard(conn, job_id, expected)
    assignments = ["status = ?", "stage = ?", *(f"{name} = ?" for name in fields)]
    # 转回 running 时阶段取这类任务的第一个阶段（与认领时的写法相同）；validating 固定是"校验并写入"。
    stage = FIRST_STAGE.get(row["job_type"], FIRST_STAGE[JOB_TYPE]) if to == "running" else STAGES.get(to)
    changed = conn.execute(f"UPDATE analysis_jobs SET {', '.join(assignments)} WHERE id = ? AND status = ?", (to, stage, *fields.values(), job_id, expected)).rowcount
    if changed != 1:  # 同一个写事务里读到的状态不会被别的写者改掉：走不到这里
        raise RuntimeError(f"任务 {job_id} 的状态更新没有生效：{expected} → {to}")


def transition(job_id: str, expected: str, to: str, **fields) -> None:
    with transaction() as conn:
        transition_in(conn, job_id, expected, to, **fields)


def set_stage(job_id: str, stage: str) -> None:
    """把进行中的任务标到它自己的另一个阶段（只用于显示）。它同时是检查点：任务已请求取消、被别的实例结束或任务行消失，都抛 JobStopped。

    阶段必须是这类任务自己的（JOB_STAGES），否则是程序错误：在碰数据库之前抛 RuntimeError。
    """
    if stage not in {name for stages in JOB_STAGES.values() for name in stages}:
        raise RuntimeError(f"未知的任务阶段：{stage}")
    with transaction() as conn:
        row = guard(conn, job_id, "running")
        if stage not in JOB_STAGES.get(row["job_type"], ()):
            raise RuntimeError(f"{row['job_type']} 类任务没有 {stage} 这个阶段")
        changed = conn.execute("UPDATE analysis_jobs SET stage = ? WHERE id = ? AND status = 'running'", (stage, job_id)).rowcount
        if changed != 1:  # 同一个写事务里刚确认过状态：走不到这里
            raise RuntimeError(f"任务 {job_id} 的阶段没有更新：{stage}")


def claim_job(job_id: str) -> bool:
    """认领排队中的任务。影响行数是 1 才算认领到：两个进程或两个线程抢同一个任务，只有一个成功。认领后的阶段取这类任务的第一个阶段。"""
    stages = " ".join(f"WHEN '{kind}' THEN '{first}'" for kind, first in FIRST_STAGE.items())
    with transaction() as conn:
        return conn.execute(
            f"UPDATE analysis_jobs SET status = 'running', stage = CASE job_type {stages} ELSE ? END, attempt = attempt + 1, started_at = ? WHERE id = ? AND status = 'queued'",
            (STAGES["running"], now(), job_id),
        ).rowcount == 1


# ---------- 审计与收尾 ----------


def _audit(conn: sqlite3.Connection, action: str, detail: dict) -> None:
    conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(NULL, ?, ?, ?)", (action, json.dumps(detail, ensure_ascii=False), now()))


def _cancelled_audit(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    # job_type 与失败审计一样带着：符合性与重排任务的 units_total 是计划的调用上限，不是单元数，界面要按任务类型写摘要。
    _audit(conn, "analysis_job_cancelled", {"job_id": row["id"], "job_type": row["job_type"], "units_done": row["units_done"], "units_total": row["units_total"], "llm_calls": row["llm_calls"]})


def settle_stopped(job_id: str, reason: str) -> None:
    """工作线程停下之后的收尾，不会因为任务的状态而抛错。

    cancelled 是用户取消，任务仍归本实例：转成 cancelled 并写审计；missing 是文档被删除后任务行随之没了，taken_over 是任务已被别的实例
    结束或移走：这两种什么都不做，不转换、不写库、不写审计。shutdown 是服务正在关停：任务保持进行中，下次启动时由
    recover_interrupted_jobs 标成已中断，同样不在这里写库（关停的时候数据库未必还写得进去）。
    """
    if reason == "cancelled":
        with transaction() as conn:
            changed = conn.execute(
                f"UPDATE analysis_jobs SET status = 'cancelled', cancel_requested = 1, finished_at = ?, stage = NULL WHERE id = ? AND {_RUNNING_CLAUSE} AND cancel_requested = 1",
                (now(), job_id),
            ).rowcount
            if changed == 1:
                _cancelled_audit(conn, _job_row(conn, job_id))
            else:  # 取消之后、收尾之前任务被别的实例标成了 interrupted，或文档已被删除：保持原状
                logger.warning("任务 %s 请求过取消，但收尾时它已不在进行中，未改成 cancelled", job_id)
    elif reason == "taken_over":
        logger.warning("任务 %s 已被别的实例结束或移走，本实例停止处理它", job_id)
    elif reason == "shutdown":
        logger.info("服务关停，任务 %s 没有跑完：下次启动时会被标成已中断", job_id)


def fail_job(job_id: str, code: str, message: str) -> None:
    """把仍在进行中的任务记为失败并写审计。任务行已不存在，或已被别的实例结束时不转换、不写审计，只记一条警告日志。"""
    message = clip(message, ERROR_LIMIT)
    with transaction() as conn:
        changed = conn.execute(
            f"UPDATE analysis_jobs SET status = 'failed', error_code = ?, error = ?, finished_at = ?, stage = NULL WHERE id = ? AND {_RUNNING_CLAUSE}",
            (code, message, now(), job_id),
        ).rowcount
        if changed == 1:
            row = _job_row(conn, job_id)
            _audit(conn, "analysis_job_failed", {"job_id": job_id, "job_type": row["job_type"], "mode": row["mode"], "error_code": code, "error": message, "units_done": row["units_done"], "units_total": row["units_total"], "llm_calls": row["llm_calls"]})
            return
    logger.warning("任务 %s 没有记为失败（%s）：它已不存在，或已被别的实例结束", job_id, code)


def recover_interrupted_jobs() -> list[str]:
    """服务启动时的恢复：上个进程留下的排队中、进行中的任务标成 interrupted，不自动续跑。返回它们的 id。"""
    timestamp = now()
    with transaction() as conn:
        rows = conn.execute(f"SELECT id FROM analysis_jobs WHERE {_ACTIVE_CLAUSE}").fetchall()
        if not rows:
            return []
        conn.execute(
            f"UPDATE analysis_jobs SET status = 'interrupted', error_code = 'service_restarted', error = ?, finished_at = ?, stage = NULL WHERE {_ACTIVE_CLAUSE}",
            (RESTARTED_MESSAGE, timestamp),
        )
        for row in rows:
            _audit(conn, "analysis_job_interrupted", {"job_id": row["id"], "reason": "service_restarted"})
    return [row["id"] for row in rows]


# ---------- 增、改 ----------


def llm_for(mode: str) -> LLMProvider | None:
    """rules 模式用不到模型，模型配置有问题也不影响它；其余模式下配置有问题就让 LLMError 冒出去，明确失败，不悄悄退回规则通道。"""
    return None if mode == "rules" else get_llm()


def check_job_settings(mode: str, llm: LLMProvider | None = None, *, not_configured_message: str = NOT_CONFIGURED_REQUEST) -> None:
    """发起任务之前先过一遍：需要模型的模式没有模型就明确拒绝；预算与并发配置写错时抛 LLMError。规则模式不读任何模型配置。

    not_configured_message 是没有模型时给使用者看的说明：抽取、符合性建议、检索重排各有一句。
    """
    if mode in NEEDS_MODEL:
        if llm is None:
            raise AnalysisError("llm_not_configured", not_configured_message)
        job_limits()


def create_job(document_id: str, mode: str, *, llm: LLMProvider | None = None, retry_of_job_id: str | None = None) -> tuple[dict, bool]:
    """新建抽取任务，返回 (任务对象, 是否新建)。同一文档、同一模式已有进行中且未请求取消的任务时不重复创建，返回那个任务。"""
    if llm is None:
        llm = llm_for(mode)
    check_job_settings(mode, llm)
    if mode not in ("rules", *NEEDS_MODEL):
        raise AnalysisError("invalid_mode", f"不支持的抽取模式：{mode}（可选 rules / llm / hybrid）")
    from .services.extraction_runs import blocks_from_rows  # extraction_runs 要用本模块的错误类型：放在函数里，避免模块之间循环导入

    # 读文档和块不占着写锁；文档入库之后内容不会再变，这里读到的就是入库时的样子。
    with connect() as conn:
        document = conn.execute("SELECT id, sha256, parser_version FROM documents WHERE id = ?", (document_id,)).fetchone()
        rows = list_blocks(conn, document_id) if document is not None else []
    if document is None:
        raise AnalysisError("not_found", "文档不存在")
    if not rows:
        raise AnalysisError("no_blocks", NO_BLOCKS_LEGACY)
    blocks = blocks_from_rows(rows)
    units_total = 0
    if mode in NEEDS_MODEL:
        units_total = len(llm_extraction.build_units(blocks, llm_extraction.unit_chars()))  # 规划是确定性的，不调用模型
        if units_total == 0:
            raise AnalysisError("no_blocks", NO_BLOCKS_TEXT)
    digest = job_input_hash(document_id, document["sha256"], document["parser_version"], blocks, mode)
    with transaction() as conn:
        if conn.execute("SELECT 1 FROM documents WHERE id = ?", (document_id,)).fetchone() is None:  # 重读：读块之后文档可能已被删除
            raise AnalysisError("not_found", "文档不存在")
        if retry_of_job_id is not None:
            retry_of = conn.execute("SELECT job_type, document_id, status FROM analysis_jobs WHERE id = ?", (retry_of_job_id,)).fetchone()
            if retry_of is None or (retry_of["job_type"], retry_of["document_id"]) != (JOB_TYPE, document_id) or retry_of["status"] not in TERMINAL:
                raise AnalysisError("invalid_retry_of", INVALID_RETRY_OF)
        # 「有没有进行中的同类任务」的检查和插入在同一个写事务里：两个同时到达的请求不会各建一个。
        active = conn.execute(
            f"SELECT * FROM analysis_jobs WHERE document_id = ? AND mode = ? AND cancel_requested = 0 AND {_ACTIVE_CLAUSE} ORDER BY rowid LIMIT 1",
            (document_id, mode),
        ).fetchone()
        if active is not None:
            return job_from_row(active), False
        job_id, timestamp = str(uuid.uuid4()), now()
        conn.execute(
            "INSERT INTO analysis_jobs(id, job_type, document_id, requirement_id, mode, status, stage, attempt, cancel_requested, units_total, input_hash, provider, model, prompt_version, reasoning_effort, result_json, retry_of_job_id, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                job_id, JOB_TYPE, document_id, None, mode, "queued", None, 0, 0, units_total, digest,
                llm.provider if llm is not None else None, llm.model if llm is not None else None,
                llm_extraction.PROMPT_VERSION if llm is not None else None, getattr(llm, "reasoning_effort", None) if llm is not None else None,
                "{}", retry_of_job_id, timestamp,
            ),
        )
        _audit(conn, "analysis_job_created", {
            "job_id": job_id, "job_type": JOB_TYPE, "mode": mode, "document_id": document_id, "requirement_id": None,
            "retry_of_job_id": retry_of_job_id, "model": llm.model if llm is not None else None,
        })
        return job_from_row(_job_row(conn, job_id)), True


def request_cancel(job_id: str) -> dict:
    """请求取消，返回任务对象。排队中的任务立即取消；进行中的只置 cancel_requested，等下一个检查点。重复取消幂等。"""
    with transaction() as conn:
        row = _job_row(conn, job_id)
        if row is None:
            raise AnalysisError("not_found", "分析任务不存在")
        if row["status"] == "queued":
            conn.execute("UPDATE analysis_jobs SET status = 'cancelled', cancel_requested = 1, finished_at = ?, stage = NULL WHERE id = ?", (now(), job_id))
            _cancelled_audit(conn, row)
        elif row["status"] in ("running", "validating"):
            conn.execute("UPDATE analysis_jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
        elif row["status"] != "cancelled":
            raise AnalysisError("job_finished", JOB_FINISHED)
        return job_from_row(_job_row(conn, job_id))


# ---------- 符合性建议任务与检索重排任务 ----------

_JOB_INSERT = (
    "INSERT INTO analysis_jobs(id, job_type, document_id, requirement_id, mode, status, stage, attempt, cancel_requested, units_total, input_hash, provider, model,"
    " prompt_version, reasoning_effort, result_json, retry_of_job_id, created_at, input_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


def create_compliance_job(requirement_id: str, rerank: bool, *, llm: LLMProvider | None = None) -> tuple[dict, bool]:
    """新建符合性建议任务，返回 (任务对象, 是否新建)。同一条需求、同一个重排选项已有进行中且未请求取消的任务时不重复创建，返回那个任务。

    任务不属于任何文档（document_id 为空）：文档列表每行的"当前任务"按文档取，带上文档 id 会顶掉文档行里真正的抽取任务。
    units_total 是计划的模型调用上限（勾了重排是 2 次，否则 1 次），运行中不改：没有适用证据时一次都不调用，units_done 和 llm_calls 都是 0。
    """
    from .services import compliance  # compliance 要用本模块的遮蔽函数：放在函数里，避免模块之间循环导入

    if llm is None:
        llm = get_llm()
    check_job_settings("llm", llm, not_configured_message=NOT_CONFIGURED_COMPLIANCE)
    limits = job_limits()
    units_total = 2 if rerank else 1
    if units_total > limits.max_calls:
        raise AnalysisError("call_budget_exceeded", f"计划调用数 {units_total} 超过调用上限 {limits.max_calls}（{MAX_CALLS_VARIABLE}），未创建任务。请调大上限后重试。")
    inputs = {"rerank": bool(rerank)}
    with connect() as conn:
        requirement = conn.execute("SELECT revision FROM requirements WHERE id = ?", (requirement_id,)).fetchone()
    if requirement is None:
        raise AnalysisError("not_found", "需求不存在")
    digest = compliance.task_input_hash({
        "job_type": "compliance", "requirement_id": requirement_id, "requirement_revision": requirement["revision"],
        "prompt_version": compliance.COMPLIANCE_PROMPT_VERSION, **inputs,
    })
    with transaction() as conn:
        if conn.execute("SELECT 1 FROM requirements WHERE id = ?", (requirement_id,)).fetchone() is None:  # 重读：读修订版本之后需求可能已被删除
            raise AnalysisError("not_found", "需求不存在")
        # 「有没有进行中的同类任务」的检查和插入在同一个写事务里：两个同时到达的请求不会各建一个。
        active = conn.execute(
            f"SELECT * FROM analysis_jobs WHERE job_type = 'compliance' AND requirement_id = ? AND json_extract(input_json, '$.rerank') = ? AND cancel_requested = 0 AND {_ACTIVE_CLAUSE} ORDER BY rowid LIMIT 1",
            (requirement_id, int(bool(rerank))),
        ).fetchone()
        if active is not None:
            return job_from_row(active), False
        job_id, timestamp = str(uuid.uuid4()), now()
        conn.execute(_JOB_INSERT, (
            job_id, "compliance", None, requirement_id, "llm", "queued", None, 0, 0, units_total, digest, llm.provider, llm.model,
            compliance.COMPLIANCE_PROMPT_VERSION, getattr(llm, "reasoning_effort", None), "{}", None, timestamp, json.dumps(inputs),
        ))
        _audit(conn, "analysis_job_created", {
            "job_id": job_id, "job_type": "compliance", "mode": "llm", "document_id": None, "requirement_id": requirement_id,
            "rerank": bool(rerank), "retry_of_job_id": None, "model": llm.model,
        })
        return job_from_row(_job_row(conn, job_id)), True


def create_rerank_job(inputs: dict, *, llm: LLMProvider | None = None) -> tuple[dict, bool]:
    """新建检索重排任务，返回 (任务对象, 是否新建；总是新建)。inputs 是 {query, mode, limit, candidate_ids}：查询和这次检索的结果。

    任务不属于任何文档或需求，计划的模型调用是 1 次。
    """
    from .services import compliance

    if llm is None:
        llm = get_llm()
    check_job_settings("llm", llm, not_configured_message=NOT_CONFIGURED_RERANK)
    job_limits()
    digest = compliance.task_input_hash({"job_type": "rerank", "prompt_version": compliance.RERANK_PROMPT_VERSION, **inputs})
    with transaction() as conn:
        job_id, timestamp = str(uuid.uuid4()), now()
        conn.execute(_JOB_INSERT, (
            job_id, "rerank", None, None, "llm", "queued", None, 0, 0, 1, digest, llm.provider, llm.model,
            compliance.RERANK_PROMPT_VERSION, getattr(llm, "reasoning_effort", None), "{}", None, timestamp, json.dumps(inputs, ensure_ascii=False),
        ))
        _audit(conn, "analysis_job_created", {
            "job_id": job_id, "job_type": "rerank", "mode": "llm", "document_id": None, "requirement_id": None, "retry_of_job_id": None, "model": llm.model,
        })
        return job_from_row(_job_row(conn, job_id)), True


# ---------- 运行与工作线程 ----------


def run_job(job_id: str, should_stop: Callable[[], bool] | None = None) -> bool:
    """认领并运行一个任务，返回是否认领到了它：任务不存在或已被别人认领时什么都不做。

    任务里的任何异常都在这里收尾。收尾本身没有写成（数据库此刻写不进去）时抛 SettlePending：带着同一个收尾动作，
    由工作线程稍后补做（见 _worker_loop）。should_stop() 成立表示服务正在关停：不再提交新的单元调用，也不等在途的调用。
    """
    if not claim_job(job_id):  # 认领本身写不进去时异常原样冒出去：任务还在排队中，工作线程暂缓之后再来认领
        return False
    try:
        with connect() as conn:
            row = _job_row(conn, job_id)
        if row is None:
            return True  # 刚认领文档就被删掉了：任务行随之级联删除，没有东西可跑
        job = job_from_row(row)
        if job["job_type"] == JOB_TYPE:
            from .services.extraction_job import run_extraction_job  # extraction_job 要用本模块的检查点：放在函数里，避免模块之间循环导入
            run_extraction_job(job, should_stop)
        elif job["job_type"] == "compliance":
            from .services.compliance_job import run_compliance_job
            run_compliance_job(job, should_stop)
        elif job["job_type"] == "rerank":
            from .services.compliance_job import run_rerank_job
            run_rerank_job(job, should_stop)
        else:
            raise RuntimeError(f"未支持的任务类型：{job['job_type']}")
    except JobStopped as exc:
        reason = exc.reason  # except 子句结束时 exc 会被清掉：要留给收尾闭包用的值先取出来
        _settle(job_id, lambda: settle_stopped(job_id, reason))
    except AnalysisError as exc:
        _settle(job_id, _failure(job_id, exc.code, exc.message))
    except LLMError as exc:
        _settle(job_id, _failure(job_id, "llm_configuration_invalid", f"模型或任务配置有误：{exc}"))
    except Exception as exc:  # noqa: BLE001 - 任务里的任何异常都要落到任务行上，不能让调用方只看到一段 traceback
        _settle(job_id, _failure(job_id, "internal_error", f"未预期的错误：{_describe(exc)}"))
    return True


def _failure(job_id: str, code: str, message: str) -> Callable[[], None]:
    """一个失败收尾：错误码和说明在这里就定下来，之后什么时候执行都是同一个收尾。"""
    return lambda: fail_job(job_id, code, message)


def _settle(job_id: str, settle: Callable[[], None]) -> None:
    """执行收尾。收尾没有写成时抛 SettlePending，带着同一个收尾动作，由工作线程稍后补做。"""
    try:
        settle()
    except Exception as error:  # noqa: BLE001 - 典型是数据库被别的写者占着；任务已被认领，收尾丢了就再也没人做
        raise SettlePending(job_id, settle, error) from error


def _finish_settles(unsettled: dict[str, tuple[Callable[[], None], float]]) -> None:
    """补做之前没写成的收尾：认领之后因意外错误停下、当时数据库写不进去的任务。

    还是写不进去的留着，暂缓一会儿再试；写成了，或者任务已被别的实例结束、移走，就不再管它。
    """
    for job_id, (settle, not_before) in list(unsettled.items()):
        if time.monotonic() < not_before:
            continue
        unsettled[job_id] = (settle, time.monotonic() + DEFER_SECONDS)  # 先记下最早下次补做的时刻：这次没写成也不会马上又试
        try:
            settle()
        except Exception as exc:  # noqa: BLE001 - 只记日志：补做收尾不能让工作线程退出
            logger.error("任务 %s 的收尾仍没有写成，稍后继续补做：%s", job_id, _describe(exc))
        else:
            del unsettled[job_id]


def _next_queued_job(deferred: dict[str, float], lock: threading.Lock, job_types: Sequence[str] = (JOB_TYPE,)) -> str | None:
    """最早的排队中任务里属于这几类的那个，跳过暂缓中的。抽取线程只取抽取任务，符合性线程取符合性与重排任务。"""
    with connect() as conn:
        rows = conn.execute(f"SELECT id FROM analysis_jobs WHERE status = 'queued' AND job_type IN ({','.join('?' * len(job_types))}) ORDER BY created_at, rowid", tuple(job_types)).fetchall()
    with lock:
        current = time.monotonic()
        for row in rows:
            until = deferred.get(row["id"])
            if until is not None and until > current:
                continue
            deferred.pop(row["id"], None)
            return row["id"]
    return None


def _worker_loop(stop: threading.Event, deferred: dict[str, float], lock: threading.Lock, job_types: Sequence[str] = (JOB_TYPE,)) -> None:
    unsettled: dict[str, tuple[Callable[[], None], float]] = {}  # 收尾还没写成的任务：要补做的收尾，和最早下次补做的时刻
    while not stop.is_set():
        job_id = None
        try:
            _finish_settles(unsettled)
            job_id = _next_queued_job(deferred, lock, job_types)
            if job_id is None:
                stop.wait(POLL_SECONDS)
                continue
            run_job(job_id, should_stop=stop.is_set)
        except SettlePending as pending:
            # 任务已经被认领，不会再出现在排队里：不记下来补做，它就永远停在"进行中"，取消也只置标记。
            logger.error("任务 %s 的收尾没有写成，稍后补做：%s", pending.job_id, pending)
            unsettled[pending.job_id] = (pending.settle, time.monotonic() + DEFER_SECONDS)
        except Exception as exc:  # noqa: BLE001 - 工作线程不能因为一个任务的异常退出，否则排队里的任务再也没人执行
            # 不带 traceback：异常文本里可能有模型输出的原文。出错的任务暂缓一会儿再试，不让它一直排在队首被反复取出。
            logger.error("工作线程处理任务 %s 时出错：%s", job_id or "（取任务时）", _describe(exc))
            if job_id is not None:
                with lock:
                    deferred[job_id] = time.monotonic() + DEFER_SECONDS
            stop.wait(POLL_SECONDS)


def start_workers() -> Callable[[], None]:
    """启动工作线程，返回停止函数：置位停止事件并 join，最多等几秒。

    服务关停时工作线程不再提交新的单元调用，也不等在途的模型调用（它跑在守护线程上，不会拦住进程退出）；
    没跑完的任务保持进行中，下次启动时被标成已中断。

    线程数配置为 0 时什么都不启动，停止函数是空操作。暂缓表和待补做的收尾只在内存里，进程重启即清空
    （没来得及补做的收尾随进程一起消失：那个任务同样在下次启动时被标成已中断）。
    只要启动了抽取线程，就另起一条 compliance-worker-1 跑符合性与重排任务：它跑同一个循环，共用同一组停止事件、暂缓表和锁。
    """
    stop, deferred, lock = threading.Event(), {}, threading.Lock()
    count = worker_count()
    threads = [threading.Thread(target=_worker_loop, args=(stop, deferred, lock), name=f"analysis-worker-{index + 1}", daemon=True) for index in range(count)]
    if count > 0:
        threads.append(threading.Thread(target=_worker_loop, args=(stop, deferred, lock, COMPLIANCE_JOB_TYPES), name=COMPLIANCE_WORKER_NAME, daemon=True))
    for thread in threads:
        thread.start()

    def stop_workers() -> None:
        stop.set()
        for thread in threads:
            thread.join(STOP_TIMEOUT_SECONDS)

    return stop_workers
