"""证据条目的接口：录入（三张表与审计）、校验、向量算不出来时不创建、列表与读取、撤销，以及撤销之后检索不再返回它。

全部走 TestClient，每个用例用自己的临时库（夹具写法同 tests/test_api.py），不读 .env、不调用真实模型：向量用本地哈希向量，
需要模型返回时用 tests/fakes.py 的 FakeLLM（只替换 server.jobs.get_llm 这一个入口）。
"""
from __future__ import annotations

import json
import struct
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

import server.jobs as jobs_module
from server import jobs
from server.db import connect
from server.embeddings import get_provider
from server.embeddings.local import LocalHashEmbedding
from server.main import app
from server.services import compliance
from server.services.evidence import EVIDENCE_KINDS, evidence_search_text
from server.services.retrieval import fts_content
from fakes import FakeLLM, fake_compliance

PRODUCT = {"kind": "product_data", "title": "S13-240 产品数据表", "content": "S13-240 型变压器额定容量 240 MVA，出厂试验记录见本表。", "source_ref": "S13-240 产品数据表 · 第 3 页", "scope": {"型号": "S13-240"}, "valid_from": "2026-01-01"}
ITEM_KEYS = {"id", "kind", "title", "content", "source_ref", "scope", "valid_from", "valid_until", "version", "revoked_at", "revoke_reason", "created_at"}
TABLES = ("evidence_items", "evidence_fts", "evidence_embeddings")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "evidence.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_DIM", "256")
    for key in ("CYBERTRON_LLM_BASE_URL", "CYBERTRON_LLM_MODEL", "CYBERTRON_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    with TestClient(app) as test_client:
        yield test_client


def add(client, **overrides):
    return client.post("/api/evidence", json={**PRODUCT, **overrides})


def counts() -> dict:
    """三张证据表和证据审计的行数：被拒绝的请求、算不出向量的请求一行都不该留下。"""
    with connect() as conn:
        return {
            **{table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in TABLES},
            "created": conn.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'evidence_created'").fetchone()[0],
            "revoked": conn.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'evidence_revoked'").fetchone()[0],
        }


def audits(action: str) -> list[dict]:
    with connect() as conn:
        return [json.loads(row["detail"]) for row in conn.execute("SELECT detail FROM audit_events WHERE action = ? ORDER BY id", (action,))]


def requirement(client, contains: str) -> dict:
    return next(item for item in client.get("/api/requirements").json()["items"] if contains in item["original_text"])


def use_fake_model(monkeypatch, script=fake_compliance) -> FakeLLM:
    fake = FakeLLM(lambda user: script(user))
    monkeypatch.setattr(jobs_module, "get_llm", lambda: fake)
    return fake


def generate(client, requirement_id: str, rerank: bool = False) -> tuple[dict, dict]:
    """生成一条符合性建议并同步跑完任务（工作线程数为 0）。返回 (任务对象, 最新一条建议)。"""
    created = client.post(f"/api/requirements/{requirement_id}/compliance-suggestions", json={"rerank": rerank})
    assert created.status_code == 201, created.text
    assert jobs.run_job(created.json()["id"]) is True
    job = client.get(f"/api/analysis/jobs/{created.json()['id']}").json()
    detail = client.get(f"/api/requirements/{requirement_id}").json()
    return job, detail["compliance_suggestions"][0]


def test_creating_evidence_indexes_its_text_and_audits_it(client):
    created = add(client, valid_until="2027-12-31", version="2")
    assert created.status_code == 201, created.text
    item = created.json()
    assert set(item) == ITEM_KEYS
    assert (item["kind"], item["title"], item["content"], item["source_ref"], item["scope"], item["valid_from"], item["valid_until"], item["version"]) == (
        "product_data", PRODUCT["title"], PRODUCT["content"], PRODUCT["source_ref"], {"型号": "S13-240"}, "2026-01-01", "2027-12-31", "2",
    )
    assert item["revoked_at"] is None and item["revoke_reason"] is None and item["created_at"]
    assert counts() == {"evidence_items": 1, "evidence_fts": 1, "evidence_embeddings": 1, "created": 1, "revoked": 0}
    provider = get_provider()
    search_text = evidence_search_text({**PRODUCT, "title": item["title"], "content": item["content"]})
    vector = provider.embed([search_text])[0]
    with connect() as conn:
        # 全文索引列写的是检索文本的 fts_content，向量是按检索文本本身算出来的：逐字节等于
        assert conn.execute("SELECT content FROM evidence_fts WHERE evidence_id = ?", (item["id"],)).fetchone()[0].encode("utf-8") == fts_content(search_text).encode("utf-8")
        stored = conn.execute("SELECT provider, model, dimension, vector FROM evidence_embeddings WHERE evidence_id = ?", (item["id"],)).fetchone()
        assert stored["vector"] == struct.pack(f"{len(vector)}f", *vector)
        assert (stored["provider"], stored["model"], stored["dimension"]) == (provider.provider, provider.model, provider.dimension)
        assert conn.execute("SELECT requirement_id FROM audit_events WHERE action = 'evidence_created'").fetchone()[0] is None
    assert audits("evidence_created") == [{"evidence_id": item["id"], "kind": "product_data", "title": PRODUCT["title"], "source_ref": PRODUCT["source_ref"], "valid_from": "2026-01-01", "valid_until": "2027-12-31"}]


def test_dates_and_scope_are_optional_and_blank_scope_entries_are_dropped(client):
    bare = client.post("/api/evidence", json={"kind": "standard_clause", "title": "GB 1094.1", "content": "变压器总则。", "source_ref": "GB 1094.1-2013"})
    assert bare.status_code == 201, bare.text
    assert (bare.json()["scope"], bare.json()["valid_from"], bare.json()["valid_until"], bare.json()["version"]) == ({}, None, None, "1")
    scoped = client.post("/api/evidence", json={**PRODUCT, "scope": {"  型号  ": " S13-240 ", "地区": "   ", "  ": "华东"}})
    assert scoped.status_code == 201 and scoped.json()["scope"] == {"型号": "S13-240"}  # 去空白后键或值为空的项丢弃
    trimmed = client.post("/api/evidence", json={**PRODUCT, "title": "  带空白的标题  ", "content": "  正文  ", "source_ref": " 来源 ", "version": " 3 "})
    assert trimmed.status_code == 201 and (trimmed.json()["title"], trimmed.json()["content"], trimmed.json()["source_ref"], trimmed.json()["version"]) == ("带空白的标题", "正文", "来源", "3")
    for kind in EVIDENCE_KINDS:  # 七种类型都能录入
        assert client.post("/api/evidence", json={**PRODUCT, "kind": kind}).status_code == 201, kind


@pytest.mark.parametrize("overrides", [
    {"kind": "magic"},
    {"kind": "historical_requirement"},
    {"valid_from": "2026/01/01"},
    {"valid_from": "20260101"},
    {"valid_from": "2026-13-01"},
    {"valid_from": "2026-01-01T00:00:00"},
    {"valid_from": 20260101},
    {"valid_until": "2025-12-31"},  # 早于生效日期
    {"scope": {"型号": None}},  # 值为空（null）；只有空白的键或值则是丢弃，见上面那条用例
    {"scope": ["S13-240"]},
    {"content": "   \n "},
    {"content": ""},
    {"title": "  "},
    {"title": "标" * 201},
    {"source_ref": ""},
    {"source_ref": "来" * 301},
    {"content": "正" * 4001},
    {"version": "版" * 41},
    {"version": ""},
    {"extra": "多出来的字段"},
    {"revoked_at": "2026-01-01T00:00:00+00:00"},
    {"id": "自己指定 id"},
], ids=[
    "kind-不在七种之内", "kind-是历史需求", "日期-斜线", "日期-紧凑", "日期-月份不存在", "日期-带时间", "日期-是数字", "失效日期早于生效日期",
    "scope-值为空", "scope-不是对象", "正文只有空白", "正文为空", "标题只有空白", "标题太长", "来源为空", "来源太长", "正文太长", "版本太长", "版本为空",
    "多余字段", "多余字段-撤销时间", "多余字段-id",
])
def test_invalid_evidence_is_refused_without_writing_anything(client, overrides):
    refused = add(client, **overrides)
    assert refused.status_code == 422 and isinstance(refused.json()["detail"], list), refused.text
    assert counts() == {"evidence_items": 0, "evidence_fts": 0, "evidence_embeddings": 0, "created": 0, "revoked": 0}


def test_scope_limits_are_enforced(client):
    too_many = add(client, scope={f"键{index}": "值" for index in range(21)})
    assert too_many.status_code == 422
    assert add(client, scope={f"键{index}": "值" for index in range(20)}).status_code == 201  # 正好 20 项可以
    assert add(client, scope={"键": "值"}).status_code == 201
    assert add(client, scope={"键" * 41: "值"}).status_code == 422  # 键超过 40 字
    assert add(client, scope={"键" * 40: "值" * 200}).status_code == 201
    assert add(client, scope={"键": "值" * 201}).status_code == 422  # 值超过 200 字
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM evidence_items").fetchone()[0] == 3


def test_evidence_is_not_created_when_its_vector_cannot_be_computed(client, monkeypatch):
    def failing(self, texts):
        raise httpx.ConnectError("向量服务连不上")

    monkeypatch.setattr(LocalHashEmbedding, "embed", failing)
    refused = add(client)
    assert refused.status_code == 503 and refused.json()["detail"] == "向量计算失败，证据未创建：ConnectError"
    assert client.get("/api/evidence").json() == {"items": []}
    assert counts() == {"evidence_items": 0, "evidence_fts": 0, "evidence_embeddings": 0, "created": 0, "revoked": 0}


def test_evidence_is_listed_newest_first_filtered_by_kind_and_revoked_only_on_request(client):
    first, second, third = (add(client, **overrides) for overrides in ({"title": "第一条"}, {"title": "第二条", "kind": "price", "scope": {}, "valid_from": None}, {"title": "第三条"}))
    assert [item["id"] for item in client.get("/api/evidence").json()["items"]] == [third.json()["id"], second.json()["id"], first.json()["id"]]  # 最新在前
    assert [item["title"] for item in client.get("/api/evidence?kind=price").json()["items"]] == ["第二条"]
    assert [item["title"] for item in client.get("/api/evidence?kind=product_data").json()["items"]] == ["第三条", "第一条"]
    assert client.get("/api/evidence").json()["items"][0] == third.json()  # 列表里的对象与创建时返回的相同
    assert client.get(f"/api/evidence/{second.json()['id']}").json() == second.json()
    assert client.get(f"/api/evidence/{uuid.uuid4()}").status_code == 404 and client.get(f"/api/evidence/{uuid.uuid4()}").json()["detail"] == "证据不存在"
    refused = client.get("/api/evidence?kind=magic")
    assert refused.status_code == 400 and "不支持的证据类型：magic" in refused.json()["detail"]
    assert client.get("/api/evidence?kind=historical_requirement").status_code == 400  # 历史需求不是证据条目，不在这里列出
    revoked = client.post(f"/api/evidence/{third.json()['id']}/revoke", json={"reason": "写错了"})
    assert revoked.status_code == 200
    assert [item["id"] for item in client.get("/api/evidence").json()["items"]] == [second.json()["id"], first.json()["id"]]  # 默认不含已撤销的
    assert [item["id"] for item in client.get("/api/evidence?include_revoked=true").json()["items"]] == [third.json()["id"], second.json()["id"], first.json()["id"]]
    assert [item["id"] for item in client.get("/api/evidence?include_revoked=1&kind=product_data").json()["items"]] == [third.json()["id"], first.json()["id"]]
    assert client.get("/api/evidence?include_revoked=maybe").status_code == 422


def test_revoking_evidence_removes_its_indexes_audits_it_and_cannot_be_repeated(client, monkeypatch):
    use_fake_model(monkeypatch)
    target = requirement(client, "套管爬电比距")
    sentence = target["original_text"]
    body = {**PRODUCT, "content": f"{sentence}该型号产品的技术数据见本表。"}
    item = add(client, **body).json()
    other = add(client, title="另一条不受影响的证据", content=f"{sentence}另一份资料。").json()
    _, before = generate(client, target["id"])
    assert item["id"] in {candidate["ref"].removeprefix("evidence:") for candidate in before["retrieval_snapshot"]["candidates"]}
    refused = client.post(f"/api/evidence/{item['id']}/revoke", json={"reason": "   "})
    assert refused.status_code == 422 and refused.json()["detail"] == "撤销证据必须填写原因"
    assert client.post(f"/api/evidence/{item['id']}/revoke").status_code == 422  # 没有请求体同样是没有原因
    assert client.post(f"/api/evidence/{uuid.uuid4()}/revoke", json={"reason": "原因"}).status_code == 404
    assert client.post(f"/api/evidence/{item['id']}/revoke", json={"reason": "原因", "extra": 1}).status_code == 422
    assert client.post(f"/api/evidence/{item['id']}/revoke", json={"reason": "原" * 501}).status_code == 422
    assert counts()["revoked"] == 0
    revoked = client.post(f"/api/evidence/{item['id']}/revoke", json={"reason": "  产品数据表已更新为新一版  "})
    assert revoked.status_code == 200, revoked.text
    item = revoked.json()
    assert set(item) == ITEM_KEYS and item["revoked_at"] and item["revoke_reason"] == "产品数据表已更新为新一版"
    assert (item["title"], item["content"], item["scope"], item["valid_from"]) == (body["title"], body["content"], body["scope"], body["valid_from"])  # 其余不变：只能撤销，不能修改
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM evidence_fts WHERE evidence_id = ?", (item["id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM evidence_embeddings WHERE evidence_id = ?", (item["id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM evidence_fts WHERE evidence_id = ?", (other["id"],)).fetchone()[0] == 1  # 别的证据不受影响
    assert audits("evidence_revoked") == [{"evidence_id": item["id"], "kind": "product_data", "title": body["title"], "reason": "产品数据表已更新为新一版"}]
    assert client.get(f"/api/evidence/{item['id']}").json() == item
    again = client.post(f"/api/evidence/{item['id']}/revoke", json={"reason": "再撤销一次"})
    assert again.status_code == 409 and again.json()["detail"] == "证据已撤销，不能重复撤销"
    assert audits("evidence_revoked") == [{"evidence_id": item["id"], "kind": "product_data", "title": body["title"], "reason": "产品数据表已更新为新一版"}]
    # 撤销之后合规检索不再返回它：关键词路和向量路都没有它，新建议的快照里也没有它
    _, after = generate(client, target["id"])
    refs = {candidate["ref"] for candidate in after["retrieval_snapshot"]["candidates"]}
    assert f"evidence:{item['id']}" not in refs and f"evidence:{other['id']}" in refs
    with connect() as conn:
        current = dict(conn.execute("SELECT * FROM requirements WHERE id = ?", (target["id"],)).fetchone())
        retrieval = compliance.retrieve_evidence(conn, current)
    assert f"evidence:{item['id']}" not in retrieval["keyword"] + retrieval["vector"] and retrieval["vector_warning"] is None


def test_evidence_created_while_the_index_is_being_rebuilt_keeps_its_vector(client, monkeypatch):
    """重建索引在事务外读清单、算向量，最后才替换。这期间新录入的证据不在清单里，它的向量行不能被整表删除清掉。

    清掉的话关键词路还召回它、向量路却查不到，而且因为库里还有别的向量，连"向量索引缺失"的提示都不会有。
    """
    target = requirement(client, "套管爬电比距")
    first = add(client, content=f"{target['original_text']}第一份资料。").json()
    real = LocalHashEmbedding.embed
    during: dict = {}

    def embed(self, texts):
        if "late" not in during and not during.get("creating"):  # 重建的第一次向量计算返回之前：经接口录入一条新证据
            during["creating"] = True  # 它自己也会调一次 embed：那一次直接放行
            during["late"] = client.post("/api/evidence", json={**PRODUCT, "title": "重建期间录入的证据", "content": f"{target['original_text']}第二份资料。"}).json()
        return real(self, texts)

    monkeypatch.setattr(LocalHashEmbedding, "embed", embed)
    reindexed = client.post("/api/settings/embedding/reindex")
    assert reindexed.status_code == 200 and reindexed.json()["evidence_count"] == 1  # 清单是在那条证据录入之前读的
    late = during["late"]
    assert late["id"] and late["id"] != first["id"]
    expected = sorted([f"evidence:{first['id']}", f"evidence:{late['id']}"])
    with connect() as conn:
        assert sorted(f"evidence:{row['evidence_id']}" for row in conn.execute("SELECT evidence_id FROM evidence_embeddings")) == expected
        current = dict(conn.execute("SELECT * FROM requirements WHERE id = ?", (target["id"],)).fetchone())
        retrieval = compliance.retrieve_evidence(conn, current)
    assert sorted(ref for ref, _ in retrieval["keyword"]) == expected and sorted(ref for ref, _ in retrieval["vector"]) == expected
    assert retrieval["vector_warning"] is None
