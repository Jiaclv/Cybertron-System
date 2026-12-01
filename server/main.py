from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response

from .db import REQUIREMENT_SELECT, ROOT, connect, get_requirement, get_run, init_database, list_blocks, list_requirements, list_runs, list_suggestions, requirement_from_row, suggestion_from_row, transaction
from .embeddings import get_provider, load_env_file
from .llm import LLMError, get_llm, llm_status
from .schemas import ExtractRequest, RequirementPatch, SearchRequest
from .services.document_model import MAX_FILE_SIZE, parse_document
from .services.documents import default_mode, ingest_document, now, reindex_all, seed_database
from .services.extraction_runs import MODES, blocks_from_rows, run_extraction
from .services.llm_extraction import DEFAULT_UNIT_CHARS
from .services.retrieval import search
from .taxonomy import CATEGORIES, DISCIPLINES, RISK_LEVELS, RISK_TYPES, TAXONOMY_VERSION


@asynccontextmanager
async def lifespan(_: FastAPI):
    load_env_file()
    init_database()
    seed_database()
    yield


app = FastAPI(title="赛博坦 · 需求智能工作台", version="0.2.0", lifespan=lifespan)


def embedding_status() -> dict:
    provider = get_provider()
    with connect() as conn:
        indexed = conn.execute(
            "SELECT COUNT(*) FROM embeddings WHERE provider = ? AND model = ? AND dimension = ?",
            (provider.provider, provider.model, provider.dimension),
        ).fetchone()[0]
    return {
        **provider.describe(),
        "indexed_requirements": indexed,
        "api_key_configured": bool(getattr(provider, "api_key", "")),
        "base_url": getattr(provider, "base_url", ""),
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
    return {"modules": [
        {"key": "parser", "name": "文档解析", "state": "active", "implementation": "DocumentModel：TXT / MD / DOCX / PDF，块 ID + 页码 + 坐标 + 表格", "boundary": "扫描页只标记需要 OCR，不生成文本；DOCX 页码为估计值。"},
        {"key": "rules", "name": "规则通道", "state": "active", "implementation": "规则 v2：中英触发词，按块取句", "boundary": "没有 LLM 时的候选来源；有 LLM 时作为召回安全网和离线对照基线。"},
        {"key": "llm", "name": "LLM 需求抽取", "state": "active" if llm["configured"] else "unconfigured", "implementation": f"{llm.get('model') or '未配置模型'} · 逐块判定 + 原子需求", "boundary": "输出只是建议；未配置时明确只走规则通道，不伪装成 LLM 结果。"},
        {"key": "gates", "name": "校验门 A / B", "state": "active", "implementation": "块 ID、引文逐字、数值回查、强制表达、标签枚举", "boundary": "未通过的建议只记录原因，不进入评审界面。"},
        {"key": "embedding", "name": "Embedding 适配层", "state": "active", "implementation": "LocalHash / OpenAI-compatible API", "boundary": "模型、端点、维度均由环境配置；不会把密钥发送到前端。"},
        {"key": "retrieval", "name": "混合检索", "state": "active", "implementation": "SQLite FTS5 BM25 + 向量余弦 + RRF", "boundary": "真实执行两路召回；排序分不是正确率。"},
        {"key": "workflow", "name": "需求评审", "state": "active", "implementation": "SQLite 事务 + 修订版本 + 审计事件", "boundary": "本地单用户 MVP；企业 SSO 与多角色权限待接入。"},
        {"key": "evidence", "name": "证据模型与符合性建议", "state": "planned", "implementation": "预留证据表与校验门 C", "boundary": "尚未建证据对象，符合性仍由人工判断。"},
        {"key": "polarion", "name": "Polarion 连接器", "state": "planned", "implementation": "预留外部 REST 集成边界", "boundary": "未配置、未连接，也不会模拟写回成功。"},
    ]}


@app.get("/api/documents")
def documents() -> dict:
    with connect() as conn:
        rows = conn.execute("SELECT id, name, extension, size, sha256, status, page_count, requirement_count, created_at, embedding_model, parser_version, block_count, ocr_page_count, last_run_id FROM documents ORDER BY created_at DESC").fetchall()
    return {"items": [dict(row) for row in rows]}


@app.get("/api/documents/{document_id}")
def document_detail(document_id: str) -> dict:
    with connect() as conn:
        row = _document_row(conn, document_id)
        requirements = conn.execute(REQUIREMENT_SELECT + " WHERE r.document_id = ? ORDER BY r.needs_review DESC, r.rowid", (document_id,)).fetchall()
        runs = list_runs(conn, document_id)[:5]
    result = dict(row)
    result["pages"] = json.loads(result.pop("content_json"))
    result.pop("stored_path", None)
    result["requirements"] = [requirement_from_row(item) for item in requirements]
    result["runs"] = runs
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


@app.post("/api/documents", status_code=201)
async def upload_document(file: UploadFile = File(...), mode: str = Form("")) -> dict:
    filename = Path(file.filename or "unnamed.txt").name
    if mode and mode not in MODES:
        raise HTTPException(400, f"不支持的抽取模式：{mode}（可选 rules / llm / hybrid）")
    payload = await file.read(MAX_FILE_SIZE + 1)
    try:
        model = parse_document(filename, payload, hashlib.sha256(payload).hexdigest())
        return ingest_document(filename, payload, model, mode or default_mode(), get_llm())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(503, f"模型服务不可用，文档未入库：{exc}") from exc
    except Exception as exc:
        raise HTTPException(500, f"文档处理失败：{type(exc).__name__}；原始数据未入库") from exc


@app.post("/api/documents/{document_id}/extract")
def extract_document(document_id: str, payload: ExtractRequest) -> dict:
    with connect() as conn:
        row = _document_row(conn, document_id)
        rows = list_blocks(conn, document_id)
    if not rows:
        raise HTTPException(409, "该文档由旧版本解析，没有块信息，请删除后重新上传")
    try:
        return run_extraction(blocks_from_rows(rows), document_id, payload.mode, get_llm(), row["parser_version"])
    except LLMError as exc:
        raise HTTPException(503, f"模型服务不可用：{exc}") from exc


@app.delete("/api/documents/{document_id}")
def delete_document(document_id: str) -> dict:
    with transaction() as conn:
        row = conn.execute("SELECT name, stored_path FROM documents WHERE id = ?", (document_id,)).fetchone()
        if not row:
            raise HTTPException(404, "文档不存在")
        conn.execute("DELETE FROM requirements_fts WHERE requirement_id IN (SELECT id FROM requirements WHERE document_id = ?)", (document_id,))
        conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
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
        audits = [dict(row) for row in conn.execute("SELECT action, detail, created_at FROM audit_events WHERE requirement_id = ? ORDER BY id DESC LIMIT 20", (requirement_id,))]
        blocks = [dict(row) for row in conn.execute("SELECT id, page, idx, kind, text FROM document_blocks WHERE id IN (SELECT value FROM json_each(?)) ORDER BY idx", (json.dumps(item["block_ids"]),))] if item["block_ids"] else []
        suggestion = conn.execute("SELECT * FROM requirement_suggestions WHERE requirement_id = ? ORDER BY rowid DESC LIMIT 1", (requirement_id,)).fetchone()
    return {"requirement": item, "audits": audits, "blocks": blocks, "suggestion": suggestion_from_row(suggestion) if suggestion else None}


@app.patch("/api/requirements/{requirement_id}")
def update_requirement(requirement_id: str, patch: RequirementPatch) -> dict:
    changes = patch.model_dump(exclude_unset=True)
    clear_review = bool(changes.pop("clear_review", False))
    if not changes and not clear_review:
        raise HTTPException(400, "没有需要保存的修改")
    if changes.get("workflow_state") == "approved":
        with connect() as conn:
            current = get_requirement(conn, requirement_id)
        effective_status = changes.get("compliance_status", current["compliance_status"] if current else "unknown")
        if effective_status == "unknown":
            raise HTTPException(400, "请先确认符合性状态；证据不足的需求不能直接批准")
    with transaction() as conn:
        current = get_requirement(conn, requirement_id)
        if not current:
            raise HTTPException(404, "需求不存在")
        # 任何一次人工保存都意味着复核已经发生：顺手清掉"需复核"标记，并把原因留在审计里。
        cleared = current["review_reason"] if current["needs_review"] else None
        if cleared is not None:
            changes["needs_review"] = 0
        assignments = ", ".join(f"{key} = ?" for key in changes)
        params = list(changes.values()) + [now(), requirement_id]
        conn.execute(f"UPDATE requirements SET {assignments}, revision = revision + 1, updated_at = ? WHERE id = ?", params)
        detail = {key: value for key, value in changes.items() if key != "needs_review"}
        if cleared is not None:
            detail["cleared_review"] = cleared
        conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(?,'requirement_updated',?,?)", (requirement_id, json.dumps(detail, ensure_ascii=False), now()))
        item = get_requirement(conn, requirement_id)
    return {"requirement": item}


@app.post("/api/search")
def search_requirements(payload: SearchRequest) -> dict:
    try:
        with connect() as conn:
            items, warning = search(conn, payload.query.strip(), payload.mode, payload.limit)
        return {"items": items, "query": payload.query, "mode": payload.mode, "warning": warning, "embedding": get_provider().describe()}
    except (ValueError, httpx_error()) as exc:
        raise HTTPException(503, f"检索服务暂不可用：{exc}") from exc


def httpx_error():
    import httpx
    return httpx.HTTPError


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
    return {**llm_status(), "default_mode": default_mode(), "unit_chars": int(os.getenv("CYBERTRON_LLM_UNIT_CHARS", str(DEFAULT_UNIT_CHARS)))}


@app.post("/api/settings/llm/test")
def test_llm() -> dict:
    llm = get_llm()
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
