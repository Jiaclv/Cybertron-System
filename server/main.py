from __future__ import annotations

import csv
import io
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response

from .db import REQUIREMENT_SELECT, ROOT, connect, get_requirement, init_database, list_requirements, requirement_from_row, transaction
from .embeddings import get_provider, load_env_file
from .schemas import RequirementPatch, SearchRequest
from .services.documents import ingest_document, now, seed_database
from .services.parsing import MAX_FILE_SIZE, parse_document
from .services.retrieval import search


@asynccontextmanager
async def lifespan(_: FastAPI):
    load_env_file()
    init_database()
    seed_database()
    yield


app = FastAPI(title="赛博坦 · 需求智能工作台", version="0.1.0", lifespan=lifespan)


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


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "service": "cybertron-local", "version": "0.1.0"}


@app.get("/api/dashboard")
def dashboard() -> dict:
    with connect() as conn:
        stats = conn.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN mandatory = 1 THEN 1 ELSE 0 END) AS mandatory, SUM(CASE WHEN workflow_state = 'approved' THEN 1 ELSE 0 END) AS approved, SUM(CASE WHEN compliance_status = 'unknown' THEN 1 ELSE 0 END) AS unknown, SUM(CASE WHEN risk = 'high' THEN 1 ELSE 0 END) AS high_risk FROM requirements"
        ).fetchone()
        documents = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        disciplines = [dict(row) for row in conn.execute("SELECT discipline AS name, COUNT(*) AS value FROM requirements GROUP BY discipline ORDER BY value DESC")]
        statuses = [dict(row) for row in conn.execute("SELECT compliance_status AS name, COUNT(*) AS value FROM requirements GROUP BY compliance_status")]
        audits = [dict(row) for row in conn.execute("SELECT * FROM audit_events ORDER BY id DESC LIMIT 6")]
    return {"stats": {key: stats[key] or 0 for key in stats.keys()}, "documents": documents, "disciplines": disciplines, "statuses": statuses, "audits": audits, "embedding": embedding_status()}


@app.get("/api/modules")
def modules() -> dict:
    return {"modules": [
        {"key": "parser", "name": "文档解析", "state": "active", "implementation": "TXT / MD / CSV / JSON / PDF / DOCX", "boundary": "扫描 PDF 需要后续接入 OCR；当前明确报错。"},
        {"key": "extractor", "name": "需求候选抽取", "state": "active", "implementation": "可替换规则流水线 v1", "boundary": "保证可重放和来源定位，不宣称大模型语义召回。"},
        {"key": "embedding", "name": "Embedding 适配层", "state": "active", "implementation": "LocalHash / OpenAI-compatible API", "boundary": "模型、端点、维度均由环境配置；不会把密钥发送到前端。"},
        {"key": "retrieval", "name": "混合检索", "state": "active", "implementation": "SQLite FTS5 BM25 + 向量余弦 + RRF", "boundary": "真实执行两路召回；结果展示各自排名，不伪造置信度。"},
        {"key": "workflow", "name": "需求评审", "state": "active", "implementation": "SQLite 事务 + 修订版本 + 审计事件", "boundary": "本地单用户 MVP；企业 SSO 与多角色权限待接入。"},
        {"key": "polarion", "name": "Polarion 连接器", "state": "planned", "implementation": "预留外部 REST 集成边界", "boundary": "未配置、未连接，也不会模拟写回成功。"},
    ]}


@app.get("/api/documents")
def documents() -> dict:
    with connect() as conn:
        rows = conn.execute("SELECT id, name, extension, size, sha256, status, page_count, requirement_count, created_at, embedding_model FROM documents ORDER BY created_at DESC").fetchall()
    return {"items": [dict(row) for row in rows]}


@app.get("/api/documents/{document_id}")
def document_detail(document_id: str) -> dict:
    with connect() as conn:
        row = conn.execute("SELECT id, name, extension, size, status, page_count, requirement_count, created_at, content_json, embedding_model FROM documents WHERE id = ?", (document_id,)).fetchone()
        if not row:
            raise HTTPException(404, "文档不存在")
        requirements = conn.execute(REQUIREMENT_SELECT + " WHERE r.document_id = ? ORDER BY r.rowid", (document_id,)).fetchall()
    result = dict(row)
    result["pages"] = json.loads(result.pop("content_json"))
    result["requirements"] = [requirement_from_row(item) for item in requirements]
    return result


@app.post("/api/documents", status_code=201)
async def upload_document(file: UploadFile = File(...)) -> dict:
    filename = Path(file.filename or "unnamed.txt").name
    payload = await file.read(MAX_FILE_SIZE + 1)
    try:
        pages = parse_document(filename, payload)
        return ingest_document(filename, payload, pages)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, f"文档处理失败：{type(exc).__name__}；原始数据未确认入库") from exc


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
def requirements(query: str = "", status: str = "", discipline: str = "") -> dict:
    with connect() as conn:
        items = list_requirements(conn, query=query, status=status, discipline=discipline)
    return {"items": items, "total": len(items)}


@app.get("/api/requirements/{requirement_id}")
def requirement_detail(requirement_id: str) -> dict:
    with connect() as conn:
        item = get_requirement(conn, requirement_id)
        if not item:
            raise HTTPException(404, "需求不存在")
        audits = [dict(row) for row in conn.execute("SELECT action, detail, created_at FROM audit_events WHERE requirement_id = ? ORDER BY id DESC LIMIT 20", (requirement_id,))]
    return {"requirement": item, "audits": audits}


@app.patch("/api/requirements/{requirement_id}")
def update_requirement(requirement_id: str, patch: RequirementPatch) -> dict:
    changes = patch.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "没有需要保存的修改")
    if changes.get("workflow_state") == "approved":
        with connect() as conn:
            current = get_requirement(conn, requirement_id)
        effective_status = changes.get("compliance_status", current["compliance_status"] if current else "unknown")
        if effective_status == "unknown":
            raise HTTPException(400, "请先确认符合性状态；证据不足的需求不能直接批准")
    with transaction() as conn:
        if not get_requirement(conn, requirement_id):
            raise HTTPException(404, "需求不存在")
        assignments = ", ".join(f"{key} = ?" for key in changes)
        params = list(changes.values()) + [now(), requirement_id]
        conn.execute(f"UPDATE requirements SET {assignments}, revision = revision + 1, updated_at = ? WHERE id = ?", params)
        conn.execute("INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(?,'requirement_updated',?,?)", (requirement_id, json.dumps(changes, ensure_ascii=False), now()))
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
    from .services.documents import reindex_all
    started = time.perf_counter()
    try:
        result = reindex_all()
        return {"ok": True, **result, "elapsed_ms": round((time.perf_counter() - started) * 1000, 2)}
    except Exception as exc:
        raise HTTPException(503, f"索引重建未完成，原业务数据未改变：{type(exc).__name__}: {exc}") from exc


@app.get("/api/export/requirements.csv")
def export_requirements() -> Response:
    with connect() as conn:
        items = list_requirements(conn)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["需求ID", "来源文档", "来源位置", "需求原文", "分类", "专业", "强制", "风险", "符合性", "评审状态", "负责人", "评审意见", "修订版本"])
    for item in items:
        writer.writerow([item["id"], item["document_name"], item["source_locator"], item["original_text"], item["category"], item["discipline"], "是" if item["mandatory"] else "否", item["risk"], item["compliance_status"], item["workflow_state"], item["owner"], item["review_note"], item["revision"]])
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
