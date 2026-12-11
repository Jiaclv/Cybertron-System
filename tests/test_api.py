from __future__ import annotations

import os
import struct
import uuid

import pytest
from fastapi.testclient import TestClient

from server import jobs
from server.db import connect, transaction
from server.embeddings.local import LocalHashEmbedding
from server.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_DIM", "256")
    for key in ("CYBERTRON_LLM_BASE_URL", "CYBERTRON_LLM_MODEL", "CYBERTRON_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    with TestClient(app) as test_client:
        yield test_client


def test_seed_dashboard_and_modules(client):
    assert client.get("/api/health").json()["status"] == "ok"
    dashboard = client.get("/api/dashboard").json()
    assert dashboard["documents"] == 2
    assert dashboard["stats"]["total"] >= 15
    assert dashboard["stats"]["mandatory"] > 0
    assert dashboard["stats"]["llm_sourced"] == 0
    assert dashboard["embedding"]["provider"] == "local"
    assert dashboard["embedding"]["degraded"] is True
    assert dashboard["embedding"]["indexed_requirements"] == dashboard["stats"]["total"]
    assert dashboard["llm"]["configured"] is False
    modules = client.get("/api/modules").json()["modules"]
    states = {item["key"]: item["state"] for item in modules}
    assert states["polarion"] == "planned"
    assert states["evidence"] == "active"  # 证据条目、历史证据与符合性建议已落地
    assert states["llm"] == "unconfigured"
    assert states["gates"] == "active"
    described = {item["key"]: item["implementation"] for item in modules}
    assert "校验门 C" in described["evidence"] and "校验门 C" in described["gates"]  # 两处说明都写到门 C
    assert "可选 LLM 重排" in described["retrieval"]


def test_english_document_produces_candidates_and_block_provenance(client):
    documents = client.get("/api/documents").json()["items"]
    english = next(item for item in documents if "Addendum" in item["name"])
    assert english["requirement_count"] >= 5
    detail = client.get(f"/api/documents/{english['id']}").json()
    assert detail["runs"][0]["mode"] == "rules"
    assert detail["runs"][0]["stats"]["verdicts"]["rule_hit"] >= 5
    blocks = client.get(f"/api/documents/{english['id']}/blocks").json()["items"]
    assert blocks and all(item["id"].startswith(english["sha256"][:8]) for item in blocks)
    requirement = next(item for item in detail["requirements"] if "shall be suitable for at least 70,000" in item["original_text"])
    assert requirement["source"] == "rules" and requirement["needs_review"] is False
    assert len(requirement["block_ids"]) == 1
    full = client.get(f"/api/requirements/{requirement['id']}").json()
    assert full["blocks"][0]["id"] == requirement["block_ids"][0]
    assert "70,000" in full["blocks"][0]["text"]
    assert full["suggestion"]["validation_status"] == "accepted"
    run = client.get(f"/api/runs/{detail['runs'][0]['id']}").json()
    assert {item["verdict"] for item in run["verdict_items"]} <= {"rule_hit", "no_rule_hit", "skipped"}


def test_source_traceability_and_review_guard(client):
    requirements = client.get("/api/requirements").json()["items"]
    item = next(item for item in requirements if "套管爬电比距" in item["original_text"])
    assert item["source_locator"].startswith("第 3 页")
    assert item["discipline"] == "组件与附件"
    assert item["page"] == 3
    detail = client.get(f"/api/requirements/{item['id']}").json()
    document = client.get(f"/api/documents/{item['document_id']}").json()
    assert item["original_text"] in document["pages"][item["page"] - 1]["text"]
    assert detail["blocks"][0]["idx"] == int(item["source_locator"].split("块 ")[1])
    blocked = client.patch(f"/api/requirements/{item['id']}", json={"workflow_state": "approved"})
    assert blocked.status_code == 400
    updated = client.patch(f"/api/requirements/{item['id']}", json={"compliance_status": "partial", "workflow_state": "approved", "owner": "王工", "review_note": "需补充爬距计算依据"})
    assert updated.status_code == 200
    assert updated.json()["requirement"]["revision"] == item["revision"] + 1
    assert updated.json()["requirement"]["owner"] == "王工"
    assert detail["audits"] == []
    audits = client.get(f"/api/requirements/{item['id']}").json()["audits"]
    assert audits[0]["action"] == "requirement_updated"


def test_real_hybrid_and_semantic_search(client):
    response = client.post("/api/search", json={"query": "套管爬电比距要求", "mode": "hybrid", "limit": 8})
    assert response.status_code == 200
    data = response.json()
    assert data["items"]
    assert any("套管" in hit["requirement"]["original_text"] for hit in data["items"])
    assert any(hit["lexical_rank"] is not None for hit in data["items"])
    semantic = client.post("/api/search", json={"query": "IP54", "mode": "semantic", "limit": 3})
    assert semantic.status_code == 200
    assert semantic.json()["items"][0]["semantic_rank"] == 1


def test_upload_duplicate_export_and_delete(client):
    content = "测试技术协议\n设备应支持远程告警。\n供应商必须提供中文测试报告。\n".encode("utf-8")
    blocked = client.post("/api/documents", files={"file": ("测试协议.txt", content, "text/plain")})  # 不传模式：默认 hybrid，需要模型
    assert blocked.status_code == 409 and blocked.json()["detail"] == "LLM 未配置：请选择规则通道，或在 .env 中配置模型后重启"
    assert len(client.get("/api/documents").json()["items"]) == 2  # 文档没有入库
    uploaded = client.post("/api/documents", files={"file": ("测试协议.txt", content, "text/plain")}, data={"mode": "rules"})
    assert uploaded.status_code == 201, uploaded.text
    body = uploaded.json()
    assert set(body) == {"id", "name", "page_count", "block_count", "parser", "job"} and body["job"]["status"] == "queued"
    assert body["parser"]["blocks"] == 3
    with connect() as conn:
        assert conn.execute("SELECT requirement_count FROM documents WHERE id = ?", (body["id"],)).fetchone()[0] == 0  # 上传请求内不抽取
    jobs.run_job(body["job"]["id"])  # 工作线程数为 0（隔离夹具的默认值）：由测试同步驱动
    finished = client.get(f"/api/analysis/jobs/{body['job']['id']}").json()
    assert finished["status"] == "needs_review" and finished["result"]["requirements_created"] == 2  # 需求候选 2 条
    duplicate = client.post("/api/documents", files={"file": ("重复文件.txt", content, "text/plain")}, data={"mode": "rules"})
    assert duplicate.status_code == 400
    exported = client.get("/api/export/requirements.csv")
    assert exported.status_code == 200
    assert "设备应支持远程告警" in exported.content.decode("utf-8-sig")
    assert client.delete(f"/api/documents/{body['id']}").json()["deleted"] is True
    assert client.get(f"/api/documents/{body['id']}").status_code == 404
    assert "设备应支持远程告警" not in client.get("/api/export/requirements.csv").content.decode("utf-8-sig")


def test_upload_rejects_unknown_mode(client):
    response = client.post("/api/documents", files={"file": ("m.txt", "设备应满足要求。\n".encode("utf-8"), "text/plain")}, data={"mode": "magic"})
    assert response.status_code == 400 and "抽取模式" in response.json()["detail"]
    assert len(client.get("/api/documents").json()["items"]) == 2


def test_llm_settings_are_honest_when_unconfigured(client):
    settings = client.get("/api/settings/llm")
    assert settings.status_code == 200
    # 未配置时响应里只有这几项：没有地址、密钥或任何调优参数。
    assert set(settings.json()) == {"configured", "provider", "model", "note", "default_mode", "unit_chars"}
    assert settings.json()["configured"] is False
    assert settings.json()["default_mode"] == "hybrid"
    test = client.post("/api/settings/llm/test")
    assert test.status_code == 503
    assert "未配置" in test.json()["detail"]
    taxonomy = client.get("/api/taxonomy").json()
    assert taxonomy["status"] == "draft"
    assert "性能参数" in taxonomy["categories"] and "电磁与损耗" in taxonomy["disciplines"]


def test_llm_settings_expose_tuning_but_never_the_key(client, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_BASE_URL", "https://llm.example.invalid/v1")
    monkeypatch.setenv("CYBERTRON_LLM_MODEL", "demo-chat")
    monkeypatch.setenv("CYBERTRON_LLM_API_KEY", "api-probe-secret")
    monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", "high")
    monkeypatch.setenv("CYBERTRON_LLM_TIMEOUT", "300")
    monkeypatch.setenv("CYBERTRON_LLM_MAX_TOKENS", "32768")
    settings = client.get("/api/settings/llm")
    assert settings.status_code == 200
    body = settings.json()
    assert (body["configured"], body["model"], body["api_key_configured"]) == (True, "demo-chat", True)
    assert (body["reasoning_effort"], body["timeout"], body["max_tokens"]) == ("high", 300.0, 32768)
    assert "api-probe-secret" not in settings.text
    assert client.get("/api/modules").json()["modules"][2]["state"] == "active"


class _StubResponse:
    """模型服务的替身响应：status_code 加一个 JSON 体或一段纯文本。"""

    def __init__(self, status: int = 200, payload: dict | str = ""):
        self.status_code, self._payload = status, payload
        self.text = payload if isinstance(payload, str) else ""

    def json(self) -> dict:
        if isinstance(self._payload, str):
            raise ValueError("not json")
        return self._payload


class _Forbidden(_StubResponse):
    """服务端拒绝的错误响应：被测代码不应该去解析它的 JSON。"""

    def __init__(self):
        super().__init__(403, "forbidden")

    def json(self) -> dict:
        raise AssertionError("错误响应不应该去解析 JSON")


def _configure_llm(monkeypatch, **extra) -> None:
    """模型地址、模型名、密钥都配好。地址是本机无人监听的端口，而且下面的测试都会替换 httpx.post，不会有请求真的发出去。"""
    for key, value in {"CYBERTRON_LLM_BASE_URL": "http://127.0.0.1:9/v1", "CYBERTRON_LLM_MODEL": "demo-chat", "CYBERTRON_LLM_API_KEY": "api-probe-secret", **extra}.items():
        monkeypatch.setenv(key, value)


def _upload(client, name: str, mode: str = ""):
    content = f"{name}\n设备应支持远程告警。\n供应商必须提供中文测试报告。\n".encode("utf-8")
    return client.post("/api/documents", files={"file": (name, content, "text/plain")}, data={"mode": mode} if mode else {})


def test_misconfigured_llm_is_reported_on_every_call_and_never_treated_as_unconfigured(client, monkeypatch):
    """配置写错不是"未配置"：每次查询都报真正的原因，需要模型的操作明确失败，而不是悄悄退回规则通道。"""
    _configure_llm(monkeypatch, **{"CYBERTRON_LLM_REASONING_EFFORT": "ultra"})
    first = client.get("/api/settings/llm")
    assert first.status_code == 200 and set(first.json()) == {"configured", "provider", "model", "error", "default_mode", "unit_chars"}
    assert first.json()["configured"] is False and "取值无效：ultra" in first.json()["error"]
    for _ in range(3):  # 第二次、第三次查询不会变成"未配置"
        later = client.get("/api/settings/llm")
        assert later.status_code == 200 and later.json() == first.json()
    assert client.get("/api/dashboard").json()["llm"] == {key: value for key, value in first.json().items() if key not in ("default_mode", "unit_chars")}
    llm_module = next(item for item in client.get("/api/modules").json()["modules"] if item["key"] == "llm")
    assert llm_module["state"] == "unconfigured" and llm_module["implementation"] == f"配置有误：{first.json()['error']}"  # 模块登记表里写的也是原因，不是"未配置"
    test = client.post("/api/settings/llm/test")
    assert test.status_code == 503 and "取值无效：ultra" in test.json()["detail"] and "未配置" not in test.json()["detail"]
    for mode in ("", "hybrid", "llm"):
        for _ in range(2):
            blocked = _upload(client, f"配置有误-{mode or '默认'}.txt", mode)
            assert blocked.status_code == 503 and "取值无效：ultra" in blocked.json()["detail"], (mode, blocked.text)
    assert len(client.get("/api/documents").json()["items"]) == 2  # 文档没有入库，也没有留下"规则模式"的运行记录
    # 用户明确选择 rules 时不依赖模型，照常可用
    rules = _upload(client, "仅规则.txt", "rules")
    assert rules.status_code == 201 and rules.json()["job"]["mode"] == "rules"
    jobs.run_job(rules.json()["job"]["id"])
    assert client.get(f"/api/analysis/jobs/{rules.json()['job']['id']}").json()["status"] == "needs_review"
    stats = client.get(f"/api/documents/{rules.json()['id']}/runs").json()["items"][0]["stats"]
    assert stats["requirements_created"] == 2 and not any("LLM" in warning for warning in stats["warnings"])
    rerun = client.post("/api/analysis/jobs", json={"document_id": rules.json()["id"], "mode": "hybrid"})
    assert rerun.status_code == 503 and "取值无效：ultra" in rerun.json()["detail"]
    assert rerun.json()["detail"].startswith("模型或任务配置有误，未创建任务：")
    again = client.post("/api/analysis/jobs", json={"document_id": rules.json()["id"], "mode": "rules"})
    assert again.status_code == 201
    jobs.run_job(again.json()["id"])
    assert [run["mode"] for run in client.get(f"/api/documents/{rules.json()['id']}/runs").json()["items"]] == ["rules", "rules"]
    assert "api-probe-secret" not in test.text


def test_malformed_numeric_llm_setting_is_reported_instead_of_a_500(client, monkeypatch):
    _configure_llm(monkeypatch, **{"CYBERTRON_LLM_TIMEOUT": "600s"})
    for _ in range(2):
        settings = client.get("/api/settings/llm")
        assert settings.status_code == 200 and settings.json()["error"].startswith("CYBERTRON_LLM_TIMEOUT 取值无效：600s") and "note" not in settings.json()
    test = client.post("/api/settings/llm/test")
    assert test.status_code == 503 and "CYBERTRON_LLM_TIMEOUT 取值无效：600s" in test.json()["detail"]
    assert _upload(client, "超时写错.txt").status_code == 503
    assert client.get("/api/dashboard").status_code == 200


def test_key_echoed_by_the_model_service_never_reaches_responses_or_run_records(client, monkeypatch):
    import httpx

    _configure_llm(monkeypatch)
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _StubResponse(401, {"error": {"message": "invalid api key: api-probe-secret"}}))
    test = client.post("/api/settings/llm/test")
    assert test.status_code == 503 and test.json()["detail"].endswith("invalid api key: ***")
    documents = []
    for name, mode in (("仅模型.txt", "llm"), ("混合.txt", "hybrid")):  # 上传只建任务；任务跑起来才调用模型，然后明确失败
        uploaded = _upload(client, name, mode)
        assert uploaded.status_code == 201, uploaded.text
        job = uploaded.json()["job"]
        assert (job["mode"], job["status"]) == (mode, "queued")
        jobs.run_job(job["id"])
        finished = client.get(f"/api/analysis/jobs/{job['id']}").json()
        assert (finished["status"], finished["error_code"], finished["mode"]) == ("failed", "llm_call_failed", mode)
        assert "invalid api key: ***" in finished["error"]  # 模型服务回显的密钥被抹掉
        documents.append(uploaded.json()["id"])
    seen = test.text + client.get("/api/dashboard").text + client.get("/api/requirements").text + client.get("/api/documents").text
    for document_id in documents:
        detail = client.get(f"/api/documents/{document_id}")
        seen += detail.text
        assert detail.json()["jobs"][0]["status"] == "failed" and "invalid api key: ***" in detail.json()["jobs"][0]["error"]  # 文档详情里的任务
        assert detail.json()["requirements"] == [] and detail.json()["runs"] == []  # 没有任何规则候选，也没有运行记录：不存在自动退回
    assert not [item for item in client.get("/api/requirements").json()["items"] if item["document_id"] in documents]
    audits = client.get("/api/dashboard").json()["audits"]  # 总览里最近的事件：失败任务的审计带着遮蔽后的原因
    assert any(audit["action"] == "analysis_job_failed" and "invalid api key: ***" in audit["detail"] for audit in audits)
    assert "api-probe-secret" not in seen


def test_service_addresses_in_responses_carry_no_embedded_credentials(client, monkeypatch):
    import httpx

    _configure_llm(monkeypatch, **{"CYBERTRON_LLM_BASE_URL": "http://apiuser:url-secret@127.0.0.1:9/v1?key=url-secret"})
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "openai_compatible")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_BASE_URL", "http://embuser:emb-secret@127.0.0.1:9/v1?key=emb-secret")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_MODEL", "demo-embedding")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_DIM", "2")

    def vectors_for(url, headers, json, timeout):  # 每条输入对应一个向量，重建索引时会一次送入多条
        return _StubResponse(200, {"data": [{"index": index, "embedding": [3.0, 4.0]} for index, _ in enumerate(json["input"])]})

    monkeypatch.setattr(httpx, "post", vectors_for)
    assert client.get("/api/settings/llm").json()["base_url"] == "http://127.0.0.1:9/v1"
    assert client.get("/api/settings/embedding").json()["base_url"] == "http://127.0.0.1:9/v1"
    search = client.post("/api/search", json={"query": "远程告警", "mode": "hybrid", "limit": 3})
    assert search.status_code == 200 and search.json()["embedding"]["base_url"] == "http://127.0.0.1:9/v1"
    reindex = client.post("/api/settings/embedding/reindex")
    assert reindex.status_code == 200 and reindex.json()["base_url"] == "http://127.0.0.1:9/v1"
    responses = [client.get(path) for path in ("/api/dashboard", "/api/modules", "/api/settings/llm", "/api/settings/embedding")] + [search, reindex]
    seen = "".join(response.text for response in responses)
    assert all(leak not in seen for leak in ("url-secret", "emb-secret", "apiuser", "embuser"))
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _Forbidden())
    failed = client.post("/api/settings/embedding/test")
    assert failed.status_code == 503 and failed.json()["detail"] == "Embedding 测试失败：HTTPError: Embedding 服务返回 403"


def test_local_embedding_is_deterministic():
    provider = LocalHashEmbedding(64)
    first = provider.embed(["消防系统必须联动"])[0]
    second = provider.embed(["消防系统必须联动"])[0]
    assert first == second
    assert len(first) == 64
    assert abs(sum(value * value for value in first) - 1) < 1e-6


def test_embedding_test_endpoint_is_real(client):
    response = client.post("/api/settings/embedding/test")
    assert response.status_code == 200
    assert response.json()["dimension"] == 256
    assert response.json()["elapsed_ms"] >= 0


def test_atomic_reindex_preserves_business_records(client):
    before = client.get("/api/requirements").json()["items"]
    response = client.post("/api/settings/embedding/reindex")
    assert response.status_code == 200
    assert response.json()["count"] == len(before)
    assert response.json()["model"] == "local-hash-v1"
    after = client.get("/api/requirements").json()["items"]
    assert [(item["id"], item["revision"], item["workflow_state"]) for item in before] == [(item["id"], item["revision"], item["workflow_state"]) for item in after]
    assert client.get("/api/dashboard").json()["embedding"]["indexed_requirements"] == len(before)


def test_reindex_keeps_the_vector_of_a_requirement_ingested_while_it_was_running(client, monkeypatch):
    """重建索引只替换它读到的那些行。读清单之后才入库的需求不在清单里，它的向量本来就是按当前提供者写的：必须留着。"""
    real = LocalHashEmbedding.embed
    late: dict = {}

    def embed(self, texts):
        if "id" not in late:  # 重建的第一次向量计算返回之前：另一条需求刚入库，并写好了自己的向量
            with transaction() as conn:
                row = dict(conn.execute("SELECT * FROM requirements ORDER BY rowid LIMIT 1").fetchone())
                late["id"] = row["id"] = str(uuid.uuid4())
                row["original_text"] = row["normalized_text"] = f"{row['original_text']}（重建期间入库）"
                conn.execute(f"INSERT INTO requirements({', '.join(row)}) VALUES({', '.join('?' * len(row))})", list(row.values()))
                conn.execute(
                    "INSERT INTO embeddings(requirement_id, provider, model, dimension, vector) VALUES(?,?,?,?,?)",
                    (late["id"], "local", "local-hash-v1", 256, struct.pack("256f", *real(self, [row["normalized_text"]])[0])),
                )
        return real(self, texts)

    monkeypatch.setattr(LocalHashEmbedding, "embed", embed)
    response = client.post("/api/settings/embedding/reindex")
    assert response.status_code == 200 and response.json()["count"] == 21  # 清单是在那条需求入库之前读的
    assert client.get("/api/dashboard").json()["embedding"]["indexed_requirements"] == 22
    with connect() as conn:
        assert conn.execute("SELECT dimension FROM embeddings WHERE requirement_id = ?", (late["id"],)).fetchone()[0] == 256


def test_openai_compatible_adapter_contract(monkeypatch):
    import httpx
    from server.embeddings.openai_compatible import OpenAICompatibleEmbedding
    monkeypatch.setenv("CYBERTRON_EMBEDDING_BASE_URL", "https://embedding.example/v1")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_MODEL", "demo-embedding")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_API_KEY", "secret-test-key")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_DIM", "2")

    def fake_post(url, headers, json, timeout):
        assert url == "https://embedding.example/v1/embeddings"
        assert headers["Authorization"] == "Bearer secret-test-key"
        assert json["model"] == "demo-embedding"
        return _StubResponse(200, {"data": [{"index": 0, "embedding": [3.0, 4.0]}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    vector = OpenAICompatibleEmbedding().embed(["测试"])[0]
    assert vector == pytest.approx([0.6, 0.8])
    # 出错时不往外抛 httpx 的原始异常：它的消息里带着完整地址，而地址里可能写着凭据。
    monkeypatch.setenv("CYBERTRON_EMBEDDING_BASE_URL", "http://apiuser:url-secret@127.0.0.1:9/v1?key=url-secret")
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _Forbidden())
    provider = OpenAICompatibleEmbedding()
    with pytest.raises(httpx.HTTPError, match="^Embedding 服务返回 403$"):
        provider.embed(["测试"])
    assert provider.describe()["base_url"] == "http://127.0.0.1:9/v1"
