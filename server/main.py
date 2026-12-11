from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import struct
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from .db import REQUIREMENT_SELECT, ROOT, connect, get_requirement, get_run, init_database, list_blocks, list_requirements, list_runs, list_suggestions, requirement_from_row, suggestion_from_row, sync_suggestion_decisions, transaction
from .embeddings import get_provider, load_env_file
from .jobs import AnalysisError, check_job_settings, create_compliance_job, create_job, create_rerank_job, get_job, latest_job_summaries, latest_requirement_job, llm_for, recover_interrupted_jobs, recent_jobs, request_cancel, start_workers, worker_count
from .llm import LLMError, get_llm, llm_status
from .sanitize import display_url
from .schemas import AnalysisJobCreate, CandidateAccept, CandidateReject, ComplianceSuggestionCreate, EvidenceCreate, EvidenceRevoke, RequirementPatch, SearchRequest, SuggestionAccept, SuggestionReject
from .services import compliance, evidence
from .services.analysis_diff import DiffError, compute_diff
from .services.document_model import MAX_FILE_SIZE, parse_document
from .services.documents import default_mode, ingest_document, now, reindex_all, seed_database
from .services.evidence import EvidenceError
from .services.extraction_runs import MODES, _search_text
from .services.llm_extraction import RawRequirement, structured_errors, unit_chars
from .services.retrieval import fts_content, search
from .taxonomy import CATEGORIES, DISCIPLINES, RISK_LEVELS, RISK_TYPES, TAXONOMY_VERSION

# 任务相关请求被拒绝时的 HTTP 状态；detail 是 AnalysisError 自带的中文说明。
_JOB_ERROR_STATUS = {"not_found": 404, "no_blocks": 409, "llm_not_configured": 409, "call_budget_exceeded": 409, "job_finished": 409, "invalid_retry_of": 422}
# 需求的评审字段（原有）与候选字段的标签集：候选字段里这四个标签必须属于标签集。
_REVIEW_FIELDS = ("compliance_status", "workflow_state", "owner", "review_note")
_CANDIDATE_LABELS = {"category": CATEGORIES, "discipline": DISCIPLINES, "risk": RISK_LEVELS, "risk_type": RISK_TYPES}


@asynccontextmanager
async def lifespan(_: FastAPI):
    load_env_file()
    worker_count()  # 工作线程数写错就在迁移之前抛 RuntimeError，服务不启动
    result = init_database()  # 迁移或备份失败时抛出 MigrationError，服务不启动
    if result["applied"]:
        logger = logging.getLogger("uvicorn.error")
        logger.info("数据库已从版本 %s 升级到 %s（%s）；迁移前备份：%s", result["from_version"], result["to_version"], "、".join(result["applied"]), result["backup_path"] or "无（全新库）")
        for warning in result["warnings"]:
            logger.warning(warning)
    recover_interrupted_jobs()  # 必须先于启动工作线程：上个进程留下的任务标成已中断，新线程才不会去认领它们
    seed_database()
    stop_workers = start_workers()
    try:
        yield
    finally:
        stop_workers()


def _job_http_error(exc: AnalysisError) -> HTTPException:
    return HTTPException(_JOB_ERROR_STATUS.get(exc.code, 500), exc.message)


app = FastAPI(title="赛博坦 · 需求智能工作台", version="0.2.0", lifespan=lifespan)


def embedding_status() -> dict:
    provider = get_provider()
    with connect() as conn:
        indexed = conn.execute(
            "SELECT COUNT(*) FROM embeddings WHERE provider = ? AND model = ? AND dimension = ?",
            (provider.provider, provider.model, provider.dimension),
        ).fetchone()[0]
    described = provider.describe()
    return {
        **described,
        "indexed_requirements": indexed,
        "api_key_configured": bool(getattr(provider, "api_key", "")),
        "base_url": display_url(getattr(provider, "base_url", "")),  # 地址里可能带着凭据，给界面看之前先去掉
        "note": "本地哈希向量只用于链路联调，不代表语义模型效果。" if provider.degraded else "OpenAI-compatible Embedding API 已配置；密钥只从本地环境读取。",
    }


def _document_row(conn, document_id: str):
    row = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if not row:
        raise HTTPException(404, "文档不存在")
    return row


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "service": "cybertron-local", "version": "0.2.0"}


@app.get("/api/taxonomy")
def taxonomy() -> dict:
    return {"version": TAXONOMY_VERSION, "status": "draft", "categories": CATEGORIES, "disciplines": DISCIPLINES, "risk_levels": RISK_LEVELS, "risk_types": RISK_TYPES}


@app.get("/api/dashboard")
def dashboard() -> dict:
    with connect() as conn:
        stats = conn.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN mandatory = 1 THEN 1 ELSE 0 END) AS mandatory, SUM(CASE WHEN workflow_state = 'approved' THEN 1 ELSE 0 END) AS approved, SUM(CASE WHEN compliance_status = 'unknown' THEN 1 ELSE 0 END) AS unknown, SUM(CASE WHEN risk = 'high' THEN 1 ELSE 0 END) AS high_risk, SUM(CASE WHEN needs_review = 1 THEN 1 ELSE 0 END) AS needs_review, SUM(CASE WHEN source = 'llm' THEN 1 ELSE 0 END) AS llm_sourced FROM requirements"
        ).fetchone()
        documents = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        disciplines = [dict(row) for row in conn.execute("SELECT discipline AS name, COUNT(*) AS value FROM requirements GROUP BY discipline ORDER BY value DESC")]
        statuses = [dict(row) for row in conn.execute("SELECT compliance_status AS name, COUNT(*) AS value FROM requirements GROUP BY compliance_status")]
        audits = [dict(row) for row in conn.execute("SELECT * FROM audit_events ORDER BY id DESC LIMIT 6")]
    return {"stats": {key: stats[key] or 0 for key in stats.keys()}, "documents": documents, "disciplines": disciplines, "statuses": statuses, "audits": audits, "embedding": embedding_status(), "llm": llm_status()}


@app.get("/api/modules")
def modules() -> dict:
    llm = llm_status()
    # 配置写错时不说"未配置"：模块状态仍然只有"未启用"一种取值（界面按固定几种状态渲染），但说明文字写的是真正的原因。
    llm_implementation = f"配置有误：{llm['error']}" if llm.get("error") else f"{llm.get('model') or '未配置模型'} · 逐块判定 + 原子需求"
    return {"modules": [
        {"key": "parser", "name": "文档解析", "state": "active", "implementation": "DocumentModel：TXT / MD / DOCX / PDF，块 ID + 页码 + 坐标 + 表格", "boundary": "扫描页只标记需要 OCR，不生成文本；DOCX 页码为估计值。"},
        {"key": "rules", "name": "规则通道", "state": "active", "implementation": "规则 v2：中英触发词，按块取句", "boundary": "没有 LLM 时的候选来源；有 LLM 时作为召回安全网和离线对照基线。"},
        {"key": "llm", "name": "LLM 需求抽取", "state": "active" if llm["configured"] else "unconfigured", "implementation": llm_implementation, "boundary": "输出只是建议；未配置时需要模型的抽取明确失败、不会运行，不伪装成 LLM 结果，也不悄悄改走规则通道。"},
        {"key": "gates", "name": "校验门 A / B / C", "state": "active", "implementation": "门 A：块 ID、引文逐字、数值回查、强制表达、参数与标准号回查；门 B：标签枚举；校验门 C：证据 ID 在候选里且适用、有结论必有证据", "boundary": "未通过的建议只记录原因，不进入评审界面；被门 C 拒收的符合性建议照样落库，但永远不能被接受。"},
        {"key": "embedding", "name": "Embedding 适配层", "state": "active", "implementation": "LocalHash / OpenAI-compatible API", "boundary": "模型、端点、维度均由环境配置；不会把密钥发送到前端。"},
        {"key": "retrieval", "name": "混合检索", "state": "active", "implementation": "SQLite FTS5 BM25 + 向量余弦 + RRF，可选 LLM 重排", "boundary": "真实执行两路召回；排序分不是正确率。"},
        {"key": "workflow", "name": "需求评审", "state": "active", "implementation": "SQLite 事务 + 修订版本 + 审计事件", "boundary": "本地单用户 MVP；企业 SSO 与多角色权限待接入。"},
        {"key": "evidence", "name": "证据模型与符合性建议", "state": "active", "implementation": "证据条目 + 已批准历史需求 + 校验门 C", "boundary": "建议只是建议：人工接受才改变正式符合性；没有适用证据时保持待判断；不自动判断适用范围与需求是否匹配。"},
        {"key": "polarion", "name": "Polarion 连接器", "state": "planned", "implementation": "预留外部 REST 集成边界", "boundary": "未配置、未连接，也不会模拟写回成功。"},
    ]}


@app.get("/api/documents")
def documents() -> dict:
    with connect() as conn:
        rows = conn.execute("SELECT id, name, extension, size, sha256, status, page_count, requirement_count, created_at, embedding_model, parser_version, block_count, ocr_page_count, last_run_id FROM documents ORDER BY created_at DESC").fetchall()
        latest = latest_job_summaries(conn)  # 每个文档的当前任务：进行中的任务优先，没有进行中的才是最近结束的那个；行内显示它的状态
    return {"items": [{**dict(row), "last_job": latest.get(row["id"])} for row in rows]}


@app.get("/api/documents/{document_id}")
def document_detail(document_id: str) -> dict:
    with connect() as conn:
        row = _document_row(conn, document_id)
        requirements = conn.execute(REQUIREMENT_SELECT + " WHERE r.document_id = ? ORDER BY r.needs_review DESC, r.rowid", (document_id,)).fetchall()
        runs = list_runs(conn, document_id)[:5]
        jobs = recent_jobs(conn, document_id)
    result = dict(row)
    result["pages"] = json.loads(result.pop("content_json"))
    result.pop("stored_path", None)
    result["requirements"] = [requirement_from_row(item) for item in requirements]
    result["runs"] = runs
    result["jobs"] = jobs
    return result


@app.get("/api/documents/{document_id}/blocks")
def document_blocks(document_id: str) -> dict:
    with connect() as conn:
        row = _document_row(conn, document_id)
        blocks = list_blocks(conn, document_id)
    return {"parser_version": row["parser_version"], "block_count": row["block_count"], "ocr_page_count": row["ocr_page_count"], "items": blocks}


@app.get("/api/documents/{document_id}/runs")
def document_runs(document_id: str) -> dict:
    with connect() as conn:
        _document_row(conn, document_id)
        runs = list_runs(conn, document_id)
    return {"items": runs}


@app.get("/api/documents/{document_id}/suggestions")
def document_suggestions(document_id: str, status: str = Query("")) -> dict:
    with connect() as conn:
        _document_row(conn, document_id)
        items = list_suggestions(conn, document_id, status)
    return {"items": items}


@app.get("/api/runs/{run_id}")
def run_detail(run_id: str) -> dict:
    with connect() as conn:
        run = get_run(conn, run_id)
        if not run:
            raise HTTPException(404, "抽取运行不存在")
        verdicts = [dict(row) for row in conn.execute(
            "SELECT v.block_id, v.verdict, b.page, b.idx, b.kind, b.text FROM block_verdicts v LEFT JOIN document_blocks b ON b.id = v.block_id WHERE v.run_id = ? ORDER BY b.idx",
            (run_id,),
        )]
    return {**run, "verdict_items": verdicts}


@app.get("/api/documents/{document_id}/analysis-diff")
def analysis_diff(document_id: str, base_run_id: str = "", target_run_id: str = "") -> dict:
    """同一份文档两次抽取运行的差异。只读：不开事务，不写任何数据。两个参数都可选，不传时比较最近两次。"""
    with connect() as conn:
        _document_row(conn, document_id)
        try:
            return compute_diff(conn, document_id, base_run_id or None, target_run_id or None)
        except DiffError as exc:
            raise HTTPException(exc.status, exc.message) from exc


@app.post("/api/documents", status_code=201)
async def upload_document(file: UploadFile = File(...), mode: str = Form("")) -> dict:
    filename = Path(file.filename or "unnamed.txt").name
    if mode and mode not in MODES:
        raise HTTPException(400, f"不支持的抽取模式：{mode}（可选 rules / llm / hybrid）")
    selected = mode or default_mode()
    payload = await file.read(MAX_FILE_SIZE + 1)
    try:
        llm = llm_for(selected)
        check_job_settings(selected, llm)  # 需要模型而未配置、或配置写错：在解析和入库之前就明确失败，文档不入库
        model = await run_in_threadpool(parse_document, filename, payload, hashlib.sha256(payload).hexdigest())
        # 请求内只入库并建任务；抽取由工作线程在后台执行。
        return await run_in_threadpool(ingest_document, filename, payload, model, selected, llm)
    except AnalysisError as exc:
        raise _job_http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(503, f"模型服务不可用，文档未入库：{exc}") from exc
    except Exception as exc:
        raise HTTPException(500, f"文档处理失败：{type(exc).__name__}；原始数据未入库") from exc


@app.post("/api/analysis/jobs", status_code=201)
def create_analysis_job(payload: AnalysisJobCreate, response: Response) -> dict:
    try:
        llm = llm_for(payload.mode)
        check_job_settings(payload.mode, llm)
        job, created = create_job(payload.document_id, payload.mode, llm=llm, retry_of_job_id=payload.retry_of_job_id)
    except AnalysisError as exc:
        raise _job_http_error(exc) from exc
    except LLMError as exc:
        raise HTTPException(503, f"模型或任务配置有误，未创建任务：{exc}") from exc
    if not created:
        response.status_code = 200  # 同一文档、同一模式已有进行中的任务：没有新建，返回那个任务
    return job


@app.get("/api/analysis/jobs/{job_id}")
def analysis_job(job_id: str) -> dict:
    job = get_job(job_id)
    if job is None:
        raise HTTPException(404, "分析任务不存在")
    return job


@app.post("/api/analysis/jobs/{job_id}/cancel")
def cancel_analysis_job(job_id: str) -> dict:
    try:
        return request_cancel(job_id)  # 排队中的立即取消；进行中的只置 cancel_requested，等下一个检查点（最长要等一次模型调用返回）
    except AnalysisError as exc:
        raise _job_http_error(exc) from exc


@app.delete("/api/documents/{document_id}")
def delete_document(document_id: str) -> dict:
    with transaction() as conn:
        row = conn.execute("SELECT name, stored_path FROM documents WHERE id = ?", (document_id,)).fetchone()
        if not row:
            raise HTTPException(404, "文档不存在")
        requirement_ids = [item["id"] for item in conn.execute("SELECT id FROM requirements WHERE document_id = ?", (document_id,)).fetchall()]
        conn.execute("DELETE FROM requirements_fts WHERE requirement_id IN (SELECT id FROM requirements WHERE document_id = ?)", (document_id,))
        conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
        # 这份文档的需求不再能作为历史证据：其他需求上引用它们的符合性建议随之失效（与删除在同一个事务里）。
        # 被删需求自己的建议已经随需求级联删除，不用管。
        compliance.invalidate_for_requirements(conn, requirement_ids, compliance.DOCUMENT_DELETED_INVALID_REASON, now())
        conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(NULL,'document_deleted',?,?)", (row["name"], now()))
    Path(row["stored_path"]).unlink(missing_ok=True)
    return {"deleted": True}


@app.get("/api/requirements")
def requirements(query: str = "", status: str = "", discipline: str = "", needs_review: str = "", source: str = "") -> dict:
    only_flagged = None if needs_review in ("", "all") else needs_review in ("1", "true")
    if source and source not in ("llm", "rules"):
        raise HTTPException(400, "source 只能是 llm 或 rules")
    with connect() as conn:
        items = list_requirements(conn, query=query, status=status, discipline=discipline, needs_review=only_flagged, source=source)
    return {"items": items, "total": len(items)}


@app.get("/api/requirements/{requirement_id}")
def requirement_detail(requirement_id: str) -> dict:
    with connect() as conn:
        item = get_requirement(conn, requirement_id)
        if not item:
            raise HTTPException(404, "需求不存在")
        audits = _requirement_audits(conn, requirement_id)
        blocks = [dict(row) for row in conn.execute("SELECT id, page, idx, kind, text FROM document_blocks WHERE id IN (SELECT value FROM json_each(?)) ORDER BY idx", (json.dumps(item["block_ids"]),))] if item["block_ids"] else []
        suggestion = conn.execute("SELECT * FROM requirement_suggestions WHERE requirement_id = ? ORDER BY rowid DESC LIMIT 1", (requirement_id,)).fetchone()
        # 符合性建议（最新在前，包括被门 C 拒收的）和这条需求最近的符合性任务：抽屉一次请求拿全。
        compliance_suggestions = compliance.suggestions_for(conn, requirement_id)
        compliance_job = latest_requirement_job(conn, requirement_id)
    return {"requirement": item, "audits": audits, "blocks": blocks, "suggestion": suggestion_from_row(suggestion) if suggestion else None, "compliance_suggestions": compliance_suggestions, "compliance_job": compliance_job}


# 候选的决定事件：界面从这里读驳回原因（原因只存在审计里，需求行上没有）。
_DECISION_ACTIONS = ("candidate_accepted", "candidate_rejected")


def _requirement_audits(conn, requirement_id: str) -> list[dict]:
    """这条需求的审计事件，新的在前：最近 20 条，再加上不在其中的最近一条候选决定事件（接受、驳回各至多一条）。

    驳回之后这条需求再保存 20 次，决定事件就被挤出了前 20 条；不补回来的话界面上只剩"已驳回"，原因在接口里也取不到。
    补上的事件比这 20 条都旧，所以整个列表仍然是从新到旧。
    """
    audits = [dict(row) for row in conn.execute("SELECT action, detail, created_at FROM audit_events WHERE requirement_id = ? ORDER BY id DESC LIMIT 20", (requirement_id,))]
    present = {row["action"] for row in audits}
    for action in _DECISION_ACTIONS:
        if action not in present:
            latest = conn.execute("SELECT action, detail, created_at FROM audit_events WHERE requirement_id = ? AND action = ? ORDER BY id DESC LIMIT 1", (requirement_id, action)).fetchone()
            if latest:
                audits.append(dict(latest))
    return audits


def _same_as_current(field: str, value, current: dict) -> bool:
    """候选字段的新值与现值是否相同：相同的先忽略，不算人工修改。参数、标准号忽略键的顺序比较；可空的文字字段把空串和 None 看作相同。"""
    if field in ("parameters", "standards"):
        return json.dumps(value, ensure_ascii=False, sort_keys=True) == json.dumps(current[field], ensure_ascii=False, sort_keys=True)
    if field in ("modality", "risk_reason"):
        return (value or "") == (current[field] or "")
    return value == current[field]


def _candidate_assignment(field: str, value):
    """候选字段写进需求行的值：参数、标准号存成 JSON，强制义务存成 0 / 1，其余原样。"""
    if field in ("parameters", "standards"):
        return f"{field}_json", json.dumps(value, ensure_ascii=False)
    return field, int(value) if field == "mandatory" else value


def _cited_text(current: dict) -> str:
    """这条需求所引块的全文，人工改的参数、标准号对照的就是它（与校验门同一个口径）。块已经不在库里时退回原文。"""
    identifiers = current["block_ids"]
    if identifiers:
        with connect() as conn:
            rows = conn.execute(f"SELECT text FROM document_blocks WHERE id IN ({','.join('?' * len(identifiers))}) ORDER BY idx", identifiers).fetchall()
        if rows:
            return "\n".join(row["text"] for row in rows)
    return current["original_text"]


@app.patch("/api/requirements/{requirement_id}")
def update_requirement(requirement_id: str, patch: RequirementPatch) -> dict:
    """保存需求的评审字段和候选字段。候选字段与现值相同的先忽略；有改动才算人工修改（human_edited 置 1，写 candidate_edited 审计）。

    检查的顺序：需求存在（404）、有没有要保存的修改（400）、批准时符合性不能是 unknown（400）、已批准的需求不能改候选字段（409）、
    标签和参数标准号的校验（422）、驳回必须走驳回操作（422）；都通过了才在事务之外算向量，算不出来是 503，整次修改不保存。
    """
    changes = patch.model_dump(exclude_unset=True)
    # 参数、标准号统一存成键齐全的对象（name、value、unit、comparator、tolerance），与模型通道写入的形状一致：
    # exclude_unset 会把对象里请求没带的键丢掉，同一列里就会出现两种形状。
    for name in ("parameters", "standards"):
        if name in changes:
            changes[name] = [item.model_dump() for item in getattr(patch, name)]
    clear_review = bool(changes.pop("clear_review", False))
    with connect() as conn:
        current = get_requirement(conn, requirement_id)
    if not current:
        raise HTTPException(404, "需求不存在")
    review = {key: value for key, value in changes.items() if key in _REVIEW_FIELDS}
    candidate = {key: value for key, value in changes.items() if key not in _REVIEW_FIELDS and not _same_as_current(key, value, current)}
    if not review and not candidate and not clear_review:
        raise HTTPException(400, "没有需要保存的修改")
    if review.get("workflow_state") == "approved" and review.get("compliance_status", current["compliance_status"]) == "unknown":
        raise HTTPException(400, "请先确认符合性状态；证据不足的需求不能直接批准")
    if candidate and current["workflow_state"] == "approved":
        raise HTTPException(409, "需求已批准，不能修改候选内容：请先把工作流状态改回评审中")
    for field, allowed in _CANDIDATE_LABELS.items():
        if field in candidate and candidate[field] not in allowed:
            raise HTTPException(422, f"标签不在标签集里：{field}={candidate[field]}")
    if "normalized_text" in candidate and not candidate["normalized_text"].strip():
        raise HTTPException(422, "规范化需求不能为空")
    if "parameters" in candidate or "standards" in candidate:
        # 人工改的参数、标准号过与校验门相同的一组检查，对照这条需求所引块的全文；不过就是 422，什么都不写。
        raw = RawRequirement.model_validate({
            "block_ids": current["block_ids"] or ["-"], "quote": current["original_text"], "requirement_text": current["normalized_text"],
            "mandatory": current["mandatory"], "category": current["category"], "discipline": current["discipline"], "risk": current["risk"], "risk_type": current["risk_type"] or "",
            "parameters": candidate.get("parameters", []), "standards": candidate.get("standards", []),
        })
        errors = structured_errors(raw, _cited_text(current))
        if errors:
            raise HTTPException(422, f"参数或标准号没有通过校验：{'；'.join(errors)}")
    if review.get("workflow_state") == "rejected" and current["workflow_state"] != "rejected":
        raise HTTPException(422, "驳回候选必须填写原因：请使用驳回操作")
    vector, search_text = None, ""
    if "normalized_text" in candidate:
        # 向量在事务之外算，输入永远是 _search_text(...) 的原文：与入库、重建索引、查询侧是同一个约定。
        search_text = _search_text({"quote": current["original_text"], "requirement_text": candidate["normalized_text"]})
        try:
            vector = get_provider().embed([search_text])[0]
        except (httpx_error(), ValueError) as exc:
            raise HTTPException(503, f"向量计算失败，修改没有保存：{type(exc).__name__}") from exc
    with transaction() as conn:
        current = get_requirement(conn, requirement_id)
        if not current:
            raise HTTPException(404, "需求不存在")
        if candidate and current["workflow_state"] == "approved":  # 算向量的这段时间里评审员批准了它：这次候选修改不能落到已批准的需求上
            raise HTTPException(409, "需求已批准，不能修改候选内容：请先把工作流状态改回评审中")
        timestamp = now()
        state_before, state_after = current["workflow_state"], review.get("workflow_state", current["workflow_state"])
        # 任何一次人工保存都意味着复核已经发生：顺手清掉"需复核"标记，并把原因留在审计里。
        cleared = current["review_reason"] if current["needs_review"] else None
        assignments: dict = {**review}
        if cleared is not None:
            assignments["needs_review"] = 0
        # 进入批准状态时记下批准时间（它也是这条需求作为历史证据的生效日期），离开批准状态时清空。
        if state_after == "approved" and state_before != "approved":
            assignments["approved_at"] = timestamp
        elif state_after != "approved" and state_before == "approved":
            assignments["approved_at"] = None
        for field, value in candidate.items():
            column, stored = _candidate_assignment(field, value)
            assignments[column] = stored
        if candidate:
            assignments["human_edited"] = 1  # 只置 1，不清零
        sets = [*(f"{key} = ?" for key in assignments), "revision = revision + 1", "updated_at = ?"]
        conn.execute(f"UPDATE requirements SET {', '.join(sets)} WHERE id = ?", [*assignments.values(), timestamp, requirement_id])
        if vector is not None:
            # 规范化文本变了：全文索引和向量在同一个事务里更新，各自用自己的文本。fts_content 只进全文索引列。
            provider = get_provider()
            conn.execute("UPDATE requirements_fts SET content = ? WHERE requirement_id = ?", (fts_content(search_text), requirement_id))
            conn.execute(
                "UPDATE embeddings SET provider = ?, model = ?, dimension = ?, vector = ? WHERE requirement_id = ?",
                (provider.provider, provider.model, provider.dimension, struct.pack(f"{len(vector)}f", *vector), requirement_id),
            )
        # 人工把符合性改成了不同的值：正式符合性从此是人工填的值，不再依赖那条建议，这条需求已接受的符合性建议被它取代。
        # 抽屉每次保存都原样带着符合性：带着相同的值保存不动任何建议。
        superseded = compliance.supersede_accepted(conn, requirement_id, timestamp) if "compliance_status" in review and review["compliance_status"] != current["compliance_status"] else []
        if state_before == "approved" and state_after != "approved":
            # 不再是已批准的历史需求：引用它作为证据的符合性建议随之失效（与这次保存在同一个事务里）。
            compliance.invalidate_for_refs(conn, [compliance.REQUIREMENT_REF + requirement_id], compliance.UNAPPROVED_INVALID_REASON, timestamp)
        if review or cleared is not None or not candidate:
            # 评审字段有改动、清掉了标记，或者这次保存只带了 clear_review：评审事件照旧写一条。候选字段的改动另记一条 candidate_edited，
            # 它的 detail 只有"字段: [旧值, 新值]"。
            detail = {**review}
            if cleared is not None:
                detail["cleared_review"] = cleared
            if superseded:
                detail["superseded_suggestions"] = superseded
            conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(?,'requirement_updated',?,?)", (requirement_id, json.dumps(detail, ensure_ascii=False), timestamp))
        if candidate:
            edited = {field: [current[field], value] for field, value in candidate.items()}
            conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(?,'candidate_edited',?,?)", (requirement_id, json.dumps(edited, ensure_ascii=False), timestamp))
        # 关联的建议行跟着需求的工作流状态走：这次保存改了状态，它们才变。
        sync_suggestion_decisions(conn, timestamp, requirement_id=requirement_id)
        item = get_requirement(conn, requirement_id)
    return {"requirement": item}


@app.post("/api/requirements/{requirement_id}/candidate/accept")
def accept_candidate(requirement_id: str, payload: CandidateAccept) -> dict:
    """接受候选：人确认这是一条有效需求，进入评审（待评审、已驳回 → 评审中）。备注只进审计，不覆盖评审意见。"""
    note = (payload.note or "").strip() or None  # 备注只进审计
    with transaction() as conn:
        current = get_requirement(conn, requirement_id)
        if not current:
            raise HTTPException(404, "需求不存在")
        if current["workflow_state"] in ("in_review", "approved"):
            raise HTTPException(409, "候选已经接受过（评审中或已批准），无需再次接受")
        timestamp = now()
        conn.execute("UPDATE requirements SET workflow_state = 'in_review', needs_review = 0, revision = revision + 1, updated_at = ? WHERE id = ?", (timestamp, requirement_id))
        detail = {"from": current["workflow_state"], "to": "in_review", "note": note}
        if current["needs_review"]:
            detail["cleared_review"] = current["review_reason"]
        conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(?,'candidate_accepted',?,?)", (requirement_id, json.dumps(detail, ensure_ascii=False), timestamp))
        sync_suggestion_decisions(conn, timestamp, requirement_id=requirement_id)
        item = get_requirement(conn, requirement_id)
    return {"requirement": item}


@app.post("/api/requirements/{requirement_id}/candidate/reject")
def reject_candidate(requirement_id: str, payload: CandidateReject) -> dict:
    """驳回候选：待评审、评审中 → 已驳回，必须带原因。原因只存在审计里；已批准的需求要先改回评审中。"""
    reason = payload.reason.strip()
    if not reason:
        raise HTTPException(422, "驳回候选必须填写原因")
    with transaction() as conn:
        current = get_requirement(conn, requirement_id)
        if not current:
            raise HTTPException(404, "需求不存在")
        if current["workflow_state"] == "approved":
            raise HTTPException(409, "需求已批准，不能驳回：请先把工作流状态改回评审中")
        timestamp = now()
        conn.execute("UPDATE requirements SET workflow_state = 'rejected', needs_review = 0, revision = revision + 1, updated_at = ? WHERE id = ?", (timestamp, requirement_id))
        detail = {"from": current["workflow_state"], "to": "rejected", "reason": reason}
        if current["needs_review"]:
            detail["cleared_review"] = current["review_reason"]  # review_reason 留在需求行上
        conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(?,'candidate_rejected',?,?)", (requirement_id, json.dumps(detail, ensure_ascii=False), timestamp))
        sync_suggestion_decisions(conn, timestamp, requirement_id=requirement_id)
        item = get_requirement(conn, requirement_id)
    return {"requirement": item}


@app.post("/api/search")
def search_requirements(payload: SearchRequest, response: Response) -> dict:
    query = payload.query.strip()
    try:
        with connect() as conn:
            items, warning = search(conn, query, payload.mode, payload.limit)
        result = {"items": items, "query": payload.query, "mode": payload.mode, "warning": warning, "embedding": get_provider().describe()}
    except (ValueError, httpx_error()) as exc:
        raise HTTPException(503, f"检索服务暂不可用：{exc}") from exc
    if not payload.rerank:  # 不重排时行为与响应不变
        return result
    try:  # 重排是模型调用，走任务：这里先照常返回未重排的结果（202），任务结束后结果在任务对象里
        job, _ = create_rerank_job({"query": query, "mode": payload.mode, "limit": payload.limit, "candidate_ids": [item["requirement"]["id"] for item in items]})
    except AnalysisError as exc:
        raise _job_http_error(exc) from exc
    except LLMError as exc:
        raise HTTPException(503, f"模型或任务配置有误，未创建任务：{exc}") from exc
    response.status_code = 202
    return {**result, "job_id": job["id"]}


def httpx_error():
    import httpx
    return httpx.HTTPError


# ---------- 证据条目 ----------


@app.post("/api/evidence", status_code=201)
def create_evidence(payload: EvidenceCreate) -> dict:
    """录入一条证据条目。向量在事务之外算：算不出来是 503，证据不创建（这时什么都没写，也没有审计）。"""
    try:
        return evidence.create_evidence(payload.model_dump())
    except (ValueError, httpx_error()) as exc:
        raise HTTPException(503, f"向量计算失败，证据未创建：{type(exc).__name__}") from exc


@app.get("/api/evidence")
def evidence_items(kind: str = Query(""), include_revoked: bool = Query(False)) -> dict:
    """证据条目，最新在前。默认不含已撤销的；include_revoked 为真时一并返回。"""
    if kind and kind not in evidence.EVIDENCE_KINDS:
        raise HTTPException(400, f"不支持的证据类型：{kind}（可选 {' / '.join(evidence.EVIDENCE_KINDS)}）")
    with connect() as conn:
        items = evidence.list_evidence(conn, kind, include_revoked)
    return {"items": items}


@app.get("/api/evidence/{evidence_id}")
def evidence_detail(evidence_id: str) -> dict:
    with connect() as conn:
        item = evidence.get_evidence(conn, evidence_id)
    if item is None:
        raise HTTPException(404, "证据不存在")
    return item


@app.post("/api/evidence/{evidence_id}/revoke")
def revoke_evidence(evidence_id: str, payload: EvidenceRevoke | None = None) -> dict:
    """撤销一条证据，必须带原因。撤销与"让引用它的建议失效"在同一个事务里：当前生效的已接受建议失效时，对应的需求被打上需复核。"""
    reason = payload.reason.strip() if payload is not None else ""
    if not reason:
        raise HTTPException(422, "撤销证据必须填写原因")
    try:
        return compliance.revoke_evidence(evidence_id, reason)
    except EvidenceError as exc:
        raise HTTPException(exc.status, exc.message) from exc


# ---------- 符合性建议 ----------


@app.post("/api/requirements/{requirement_id}/compliance-suggestions", status_code=201)
def start_compliance_suggestion(requirement_id: str, response: Response, payload: ComplianceSuggestionCreate | None = None) -> dict:
    """发起符合性建议任务（返回 201）。不带请求体就是不重排。同一条需求、同一个重排选项已有进行中且未请求取消的任务时不重复创建，返回 200 和那个任务。"""
    try:
        job, created = create_compliance_job(requirement_id, payload.rerank if payload is not None else False)
    except AnalysisError as exc:
        raise _job_http_error(exc) from exc
    except LLMError as exc:
        raise HTTPException(503, f"模型或任务配置有误，未创建任务：{exc}") from exc
    if not created:
        response.status_code = 200
    return job


@app.get("/api/requirements/{requirement_id}/compliance-suggestions")
def compliance_suggestions(requirement_id: str) -> dict:
    with connect() as conn:
        if get_requirement(conn, requirement_id) is None:
            raise HTTPException(404, "需求不存在")
        items = compliance.suggestions_for(conn, requirement_id)
    return {"items": items}


@app.post("/api/requirements/{requirement_id}/suggestions/{suggestion_id}/accept")
def accept_compliance_suggestion(requirement_id: str, suggestion_id: str, payload: SuggestionAccept | None = None) -> dict:
    """人工接受一条符合性建议：需求与修订版本会变，调用方必须用返回的 requirement 刷新界面。带了字段就覆盖建议上的对应字段。"""
    body = payload if payload is not None else SuggestionAccept()
    overrides = {field: getattr(body, field) for field in compliance.OVERRIDABLE_FIELDS if getattr(body, field) is not None}
    try:
        requirement, suggestion = compliance.accept_suggestion(requirement_id, suggestion_id, overrides, (body.note or "").strip())
    except compliance.ComplianceError as exc:
        raise HTTPException(exc.status, exc.message) from exc
    return {"requirement": requirement, "suggestion": suggestion}


@app.post("/api/requirements/{requirement_id}/suggestions/{suggestion_id}/reject")
def reject_compliance_suggestion(requirement_id: str, suggestion_id: str, payload: SuggestionReject | None = None) -> dict:
    """人工驳回一条符合性建议，必须带原因。只改建议的决定；需求与修订版本不变。"""
    reason = payload.reason.strip() if payload is not None else ""
    if not reason:
        raise HTTPException(422, "驳回建议必须填写原因")
    try:
        requirement, suggestion = compliance.reject_suggestion(requirement_id, suggestion_id, reason)
    except compliance.ComplianceError as exc:
        raise HTTPException(exc.status, exc.message) from exc
    return {"requirement": requirement, "suggestion": suggestion}


@app.get("/api/settings/embedding")
def embedding_settings() -> dict:
    try:
        return embedding_status()
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from exc


@app.post("/api/settings/embedding/test")
def test_embedding() -> dict:
    started = time.perf_counter()
    try:
        provider = get_provider()
        vector = provider.embed(["赛博坦 Embedding 连通性测试"])[0]
        return {"ok": True, "provider": provider.provider, "model": provider.model, "dimension": len(vector), "elapsed_ms": round((time.perf_counter() - started) * 1000, 2), "sample": [round(value, 6) for value in vector[:4]]}
    except Exception as exc:
        raise HTTPException(503, f"Embedding 测试失败：{type(exc).__name__}: {exc}") from exc


@app.post("/api/settings/embedding/reindex")
def reindex_embeddings() -> dict:
    started = time.perf_counter()
    try:
        result = reindex_all()
        return {"ok": True, **result, "elapsed_ms": round((time.perf_counter() - started) * 1000, 2)}
    except Exception as exc:
        raise HTTPException(503, f"索引重建未完成，原业务数据未改变：{type(exc).__name__}: {exc}") from exc


@app.get("/api/settings/llm")
def llm_settings() -> dict:
    return {**llm_status(), "default_mode": default_mode(), "unit_chars": unit_chars()}


@app.post("/api/settings/llm/test")
def test_llm() -> dict:
    try:
        llm = get_llm()
    except LLMError as exc:
        # 配置写错时每次都报出真正的原因，不提示用户去填本来已经填过的地址、模型名和密钥。
        raise HTTPException(503, f"LLM 配置有误，无法测试：{exc}") from exc
    if llm is None:
        raise HTTPException(503, "LLM 未配置：请在 .env 中填写 CYBERTRON_LLM_BASE_URL / CYBERTRON_LLM_MODEL / CYBERTRON_LLM_API_KEY 后重启")
    started = time.perf_counter()
    try:
        response = llm.complete([
            {"role": "system", "content": "你是一个连通性测试助手，只输出 JSON。"},
            {"role": "user", "content": "请只返回 {\"ok\": true}"},
        ])
    except LLMError as exc:
        raise HTTPException(503, f"LLM 测试失败：{exc}") from exc
    return {"ok": True, "provider": llm.provider, "model": llm.model, "elapsed_ms": round((time.perf_counter() - started) * 1000, 2), "reply": response.content[:120], "prompt_tokens": response.prompt_tokens, "completion_tokens": response.completion_tokens}


@app.get("/api/export/requirements.csv")
def export_requirements() -> Response:
    with connect() as conn:
        items = list_requirements(conn)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["需求ID", "来源文档", "来源位置", "需求原文", "规范化需求", "分类", "专业", "强制", "风险", "风险类型", "风险理由", "符合性", "评审状态", "需复核", "抽取来源", "模型", "负责人", "评审意见", "修订版本", "来源块"])
    for item in items:
        writer.writerow([item["id"], item["document_name"], item["source_locator"], item["original_text"], item["normalized_text"], item["category"], item["discipline"], "是" if item["mandatory"] else "否", item["risk"], item.get("risk_type") or "", item.get("risk_reason") or "", item["compliance_status"], item["workflow_state"], "是" if item.get("needs_review") else "否", "LLM" if item.get("source") == "llm" else "规则", item.get("model") or "", item["owner"], item["review_note"], item["revision"], ";".join(item.get("block_ids") or [])])
    return Response(content="\ufeff" + output.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=cybertron-requirements.csv"})


DIST = ROOT / "app" / "dist"


@app.get("/{full_path:path}", include_in_schema=False)
def spa(full_path: str):
    if full_path.startswith("api/"):
        raise HTTPException(404, "API 不存在")
    candidate = (DIST / full_path).resolve()
    if full_path and DIST.resolve() in candidate.parents and candidate.is_file():
        return FileResponse(candidate)
    index = DIST / "index.html"
    if index.exists():
        return FileResponse(index)
    raise HTTPException(503, "前端尚未构建，请运行 npm run build 或使用 npm run dev")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server.main:app", host="127.0.0.1", port=8765, reload=False)
