from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from server.embeddings.local import LocalHashEmbedding
from server.main import app


@pytest.fixture()
def client(tmp_path):
    os.environ["CYBERTRON_DB_PATH"] = str(tmp_path / "test.db")
    os.environ["CYBERTRON_EMBEDDING_PROVIDER"] = "local"
    os.environ["CYBERTRON_EMBEDDING_DIM"] = "256"
    with TestClient(app) as test_client:
        yield test_client


def test_seed_dashboard_and_modules(client):
    assert client.get("/api/health").json()["status"] == "ok"
    dashboard = client.get("/api/dashboard")
    assert dashboard.status_code == 200
    data = dashboard.json()
    assert data["documents"] == 2
    assert data["stats"]["total"] >= 20
    assert data["stats"]["mandatory"] > 0
    assert data["embedding"]["provider"] == "local"
    assert data["embedding"]["degraded"] is True
    assert data["embedding"]["indexed_requirements"] == data["stats"]["total"]
    modules = client.get("/api/modules").json()["modules"]
    assert next(item for item in modules if item["key"] == "polarion")["state"] == "planned"


def test_source_traceability_and_review_guard(client):
    requirements = client.get("/api/requirements").json()["items"]
    item = next(item for item in requirements if "消防联动逻辑图" in item["original_text"])
    assert item["source_locator"].startswith("第 3 页")
    assert item["discipline"] == "消防"
    detail = client.get(f"/api/requirements/{item['id']}").json()
    document = client.get(f"/api/documents/{item['document_id']}").json()
    page = int(item["source_locator"].split("第 ")[1].split(" 页")[0])
    assert item["original_text"] in document["pages"][page - 1]["text"]
    blocked = client.patch(f"/api/requirements/{item['id']}", json={"workflow_state": "approved"})
    assert blocked.status_code == 400
    updated = client.patch(f"/api/requirements/{item['id']}", json={"compliance_status": "partial", "workflow_state": "approved", "owner": "王工", "review_note": "需补充故障状态证据"})
    assert updated.status_code == 200
    assert updated.json()["requirement"]["revision"] == item["revision"] + 1
    assert updated.json()["requirement"]["owner"] == "王工"
    assert detail["audits"] == []
    audits = client.get(f"/api/requirements/{item['id']}").json()["audits"]
    assert audits[0]["action"] == "requirement_updated"


def test_real_hybrid_and_semantic_search(client):
    response = client.post("/api/search", json={"query": "消防联动要求", "mode": "hybrid", "limit": 8})
    assert response.status_code == 200
    data = response.json()
    assert data["items"]
    assert any("消防" in hit["requirement"]["original_text"] for hit in data["items"])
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
    duplicate = client.post("/api/documents", files={"file": ("重复文件.txt", content, "text/plain")})
    assert duplicate.status_code == 400
    exported = client.get("/api/export/requirements.csv")
    assert exported.status_code == 200
    assert "设备应支持远程告警" in exported.content.decode("utf-8-sig")
    assert client.delete(f"/api/documents/{body['id']}").json()["deleted"] is True
    assert client.get(f"/api/documents/{body['id']}").status_code == 404
    assert "设备应支持远程告警" not in client.get("/api/export/requirements.csv").content.decode("utf-8-sig")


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
