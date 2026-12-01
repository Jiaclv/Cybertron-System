from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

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
    assert states["evidence"] == "planned"
    assert states["llm"] == "unconfigured"
    assert states["gates"] == "active"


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
    uploaded = client.post("/api/documents", files={"file": ("测试协议.txt", content, "text/plain")})
    assert uploaded.status_code == 201, uploaded.text
    body = uploaded.json()
    assert body["requirement_count"] == 2
    assert body["run"]["mode"] == "rules"
    assert body["run"]["stats"]["warnings"] and "LLM 未配置" in body["run"]["stats"]["warnings"][0]
    assert body["parser"]["blocks"] == 3
    duplicate = client.post("/api/documents", files={"file": ("重复文件.txt", content, "text/plain")})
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
    settings = client.get("/api/settings/llm").json()
    assert settings["configured"] is False
    assert settings["default_mode"] == "hybrid"
    test = client.post("/api/settings/llm/test")
    assert test.status_code == 503
    assert "未配置" in test.json()["detail"]
    taxonomy = client.get("/api/taxonomy").json()
    assert taxonomy["status"] == "draft"
    assert "性能参数" in taxonomy["categories"] and "电磁与损耗" in taxonomy["disciplines"]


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
        class FakeResponse:
            def raise_for_status(self):
                return None
            def json(self):
                return {"data": [{"index": 0, "embedding": [3.0, 4.0]}]}
        return FakeResponse()

    monkeypatch.setattr(httpx, "post", fake_post)
    vector = OpenAICompatibleEmbedding().embed(["测试"])[0]
    assert vector == pytest.approx([0.6, 0.8])
