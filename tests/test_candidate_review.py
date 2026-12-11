"""候选的评审接口：修改候选字段（PATCH 的扩展）、接受、驳回，以及建议行的决定跟着需求的工作流状态走。

全部走 TestClient，每个用例用自己的临时库（夹具写法同 tests/test_extraction_runs.py），不读 .env、不调用模型：
候选由 FakeLLM 经仅 LLM 模式的同步抽取产生，向量用本地哈希向量。
"""
from __future__ import annotations

import json
import struct
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

import server.main as main_module
from server.db import connect, list_requirements, now, transaction
from server.embeddings import get_provider
from server.embeddings.local import LocalHashEmbedding
from server.main import app
from server.services.document_model import Block, DocumentModel, Page
from server.services.documents import _store_blocks
from server.services.extraction_runs import _search_text, run_extraction
from server.services.retrieval import fts_content
from fakes import FakeLLM, requirement, verdicts_for

PARSER = "docmodel-v1"
QUOTE = "投标人应提供完整的型式试验报告。"
OLD_TEXT = "卖方须随货提供备品备件清单。"  # 旧规范化文本：含引文里没有的"备品"
NEW_TEXT = "交货时应附出厂试验报告原件。"  # 新规范化文本：含旧文本和引文里都没有的"原件"
STANDARD_TEXT = "变压器应按 GB 1094.1-2013 执行，短路阻抗：12 %（允许偏差 ± 5 %）。"
WARRANTY = "质保期为投运之日起 24 个月。"
REASON = "原文没有写明质保期的起算条件"
FLAG = f"模型标注不确定：{REASON}"
PARAMETER = {"name": "短路阻抗", "value": "12", "unit": "%", "comparator": "=", "tolerance": "± 5 %"}
STANDARD = {"code": "GB 1094.1-2013"}
BLOCKS = [Block("q1", 1, 3, "paragraph", QUOTE), Block("q2", 2, 3, "paragraph", STANDARD_TEXT), Block("q3", 3, 3, "paragraph", WARRANTY)]
APPROVED_GUARD = "需求已批准，不能修改候选内容：请先把工作流状态改回评审中"
REJECT_GUARD = "驳回候选必须填写原因：请使用驳回操作"


def script(user: str) -> dict:
    return {"verdicts": verdicts_for(user), "requirements": [
        requirement("q1", QUOTE, text=OLD_TEXT),  # 引文与规范化文本不同
        requirement("q2", STANDARD_TEXT, text="短路阻抗为 12 %，允许偏差 ± 5 %。", mandatory=True, modality="应", risk="medium", risk_reason="参数偏差影响验收", parameters=[PARAMETER], standards=[STANDARD]),
        requirement("q3", WARRANTY, uncertainty_reason=REASON),
    ]}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "review.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_DIM", "256")
    monkeypatch.delenv("CYBERTRON_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("CYBERTRON_LLM_MODEL", raising=False)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def clock(monkeypatch) -> dict:
    """接口写审计和建议行决定用的时间：测试可以拨动它，断言"decided_at 是后一次决定的时间"。"""
    holder = {"now": "2026-12-11T08:00:00+00:00"}
    monkeypatch.setattr(main_module, "now", lambda: holder["now"])
    return holder


def seed(*, rerun: bool = False) -> tuple[str, list[dict]]:
    """一份文档、三个块，用仅 LLM 模式抽出三条需求：引文与规范化文本不同的、带参数和标准号的、模型标注不确定的。返回 (文档 id, 三条需求)。

    rerun 为真时再抽取一次：每条需求再挂上一条决定还是待定的建议行（重跑时与已有需求重复的候选）。
    """
    document_id = str(uuid.uuid4())
    model = DocumentModel(filename="评审.txt", document_hash=document_id, pages=[Page(1)], blocks=BLOCKS)
    with transaction() as conn:
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model, parser_version, block_count, ocr_page_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (document_id, "评审.txt", ".txt", 10, document_id, "ready", 1, 0, now(), "[]", "", "", PARSER, len(model.blocks), 0),
        )
        _store_blocks(conn, document_id, model)
    for _ in range(2 if rerun else 1):
        run_extraction(BLOCKS, document_id, "llm", FakeLLM(script), PARSER)
    with connect() as conn:
        items = [item for item in list_requirements(conn) if item["document_id"] == document_id]
    return document_id, sorted(items, key=lambda item: item["block_ids"][0])


def detail(client, requirement_id: str) -> dict:
    return client.get(f"/api/requirements/{requirement_id}").json()


def audits(client, requirement_id: str, action: str) -> list[dict]:
    return [json.loads(item["detail"]) for item in detail(client, requirement_id)["audits"] if item["action"] == action]


def actions(client, requirement_id: str) -> list[str]:
    return [item["action"] for item in detail(client, requirement_id)["audits"]]


def row_of(requirement_id: str) -> dict:
    with connect() as conn:
        return dict(conn.execute("SELECT * FROM requirements WHERE id = ?", (requirement_id,)).fetchone())


def suggestions_of(requirement_id: str) -> list[dict]:
    """挂在这条需求上的建议行（全部列，按写入顺序）。"""
    with connect() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM requirement_suggestions WHERE requirement_id = ? ORDER BY rowid", (requirement_id,))]


def decisions_of(requirement_id: str) -> list[tuple]:
    return sorted((item["decision"], item["decided_at"]) for item in suggestions_of(requirement_id))


def index_of(requirement_id: str) -> tuple[bytes, str]:
    """库里的向量（逐字节）和全文索引列。"""
    with connect() as conn:
        vector = conn.execute("SELECT vector FROM embeddings WHERE requirement_id = ?", (requirement_id,)).fetchone()[0]
        content = conn.execute("SELECT content FROM requirements_fts WHERE requirement_id = ?", (requirement_id,)).fetchone()[0]
    return vector, content


def found(client, mode: str, query: str) -> list[str]:
    response = client.post("/api/search", json={"query": query, "mode": mode, "limit": 30})
    assert response.status_code == 200, response.text
    return [hit["requirement"]["id"] for hit in response.json()["items"]]


# ---------- 修改候选字段 ----------


def test_editing_candidate_fields_marks_them_as_human_edited_and_audits_old_and_new_values(client):
    _, (_, target, _) = seed()
    url = f"/api/requirements/{target['id']}"
    saved = client.patch(url, json={
        "normalized_text": "短路阻抗为 12 %，允许偏差 ± 5 %（主分接）。", "category": "交付与验收", "discipline": "总体与方案", "mandatory": False, "modality": None,
        "risk": "high", "risk_type": "性能与成本", "risk_reason": "人工判断：影响验收",
        "parameters": [PARAMETER, {"name": "允许偏差", "value": "5", "unit": "%", "comparator": "≤", "tolerance": None}], "standards": [{"code": "《GB 1094.1-2013》。"}],
    })
    assert saved.status_code == 200, saved.text
    item = saved.json()["requirement"]
    assert set(item) == set(target)  # 没有多出或少了字段
    assert (item["normalized_text"], item["category"], item["discipline"], item["mandatory"], item["modality"], item["risk"], item["risk_type"], item["risk_reason"]) == (
        "短路阻抗为 12 %，允许偏差 ± 5 %（主分接）。", "交付与验收", "总体与方案", False, None, "high", "性能与成本", "人工判断：影响验收",
    )
    assert item["parameters"] == [PARAMETER, {"name": "允许偏差", "value": "5", "unit": "%", "comparator": "<=", "tolerance": None}]  # 排版归一之后入库
    assert item["standards"] == [STANDARD] and item["human_edited"] is True and item["revision"] == target["revision"] + 1
    assert (item["original_text"], item["block_ids"], item["source"], item["model"], item["prompt_version"], item["workflow_state"], item["confidence"]) == (
        target["original_text"], target["block_ids"], target["source"], target["model"], target["prompt_version"], "pending", None,
    )  # 证据字段和工作流状态不动
    assert audits(client, target["id"], "candidate_edited") == [{
        "normalized_text": [target["normalized_text"], "短路阻抗为 12 %，允许偏差 ± 5 %（主分接）。"], "category": ["性能参数", "交付与验收"], "discipline": ["电磁与损耗", "总体与方案"],
        "mandatory": [True, False], "modality": ["应", None], "risk": ["medium", "high"], "risk_type": ["无", "性能与成本"], "risk_reason": ["参数偏差影响验收", "人工判断：影响验收"],
        "parameters": [[PARAMETER], [PARAMETER, {"name": "允许偏差", "value": "5", "unit": "%", "comparator": "<=", "tolerance": None}]],
    }]  # 标准号与现值相同（只是写法带了书名号和句号）：先被忽略，不算修改，也不进审计
    assert actions(client, target["id"]) == ["candidate_edited"]  # 没有评审字段：不写评审事件
    assert detail(client, target["id"])["requirement"] == item


def test_changing_only_labels_does_not_recompute_the_vector_or_the_index(client, monkeypatch):
    _, (plain, _, _) = seed()
    before = index_of(plain["id"])

    def unexpected(self, texts):
        raise AssertionError("只改标签时不应计算向量")

    monkeypatch.setattr(LocalHashEmbedding, "embed", unexpected)
    saved = client.patch(f"/api/requirements/{plain['id']}", json={"category": "交付与验收"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["requirement"]["human_edited"] is True and index_of(plain["id"]) == before
    assert audits(client, plain["id"], "candidate_edited") == [{"category": ["性能参数", "交付与验收"]}]


def test_saving_the_same_candidate_values_again_is_not_an_edit(client):
    _, (plain, _, _) = seed()
    before = row_of(plain["id"])
    same = client.patch(f"/api/requirements/{plain['id']}", json={  # 与现值相同：参数和标准号忽略键的顺序，可空的文字字段把空串和 None 看作相同
        "category": "性能参数", "discipline": "电磁与损耗", "risk": "low", "risk_type": "无", "risk_reason": None, "modality": "", "mandatory": False,
        "parameters": [], "standards": [], "normalized_text": OLD_TEXT,
    })
    assert same.status_code == 400 and same.json()["detail"] == "没有需要保存的修改"
    assert row_of(plain["id"]) == before and actions(client, plain["id"]) == []  # 没有改动：不算人工修改，修订版本不加


def test_editing_the_normalized_text_updates_the_index_and_the_vector_in_the_same_save(client):
    _, (target, _, _) = seed()
    url = f"/api/requirements/{target['id']}"
    assert target["original_text"] != target["normalized_text"] and "备品" not in target["original_text"] and "原件" not in target["normalized_text"] + target["original_text"]
    assert target["id"] in found(client, "lexical", "备品") and target["id"] not in found(client, "lexical", "原件")  # 改之前的检索文本是引文加旧规范化文本
    old_vector, old_content = index_of(target["id"])
    saved = client.patch(url, json={"normalized_text": NEW_TEXT})
    assert saved.status_code == 200, saved.text
    assert saved.json()["requirement"]["normalized_text"] == NEW_TEXT
    # 向量永远用 _search_text(...) 的原文计算：与入库、重建索引、查询侧同一个约定。库里存的必须逐字节等于它。
    search_text = _search_text({"quote": target["original_text"], "requirement_text": NEW_TEXT})
    provider = get_provider()
    vector = provider.embed([search_text])[0]
    with connect() as conn:
        stored = conn.execute("SELECT provider, model, dimension, vector FROM embeddings WHERE requirement_id = ?", (target["id"],)).fetchone()
    assert stored["vector"] == struct.pack(f"{len(vector)}f", *vector) == index_of(target["id"])[0]
    assert (stored["provider"], stored["model"], stored["dimension"]) == (provider.provider, provider.model, provider.dimension)
    wrong = provider.embed([fts_content(search_text)])[0]  # 按上一版的写法（输入写成了全文索引串）会得到的向量：文本形态与其余需求、与查询都不一致
    assert wrong != vector and stored["vector"] != struct.pack(f"{len(wrong)}f", *wrong)
    assert stored["vector"] != old_vector
    # 全文索引列写的是 fts_content(...)，并且只写在这里
    assert index_of(target["id"])[1] == fts_content(search_text) != old_content and fts_content(search_text) not in search_text
    assert target["id"] not in found(client, "lexical", "备品")  # 只出现在旧规范化文本里的词搜不到
    assert target["id"] in found(client, "lexical", "原件")  # 只出现在新文本里的词搜得到
    assert target["id"] in found(client, "lexical", "型式")  # 引文不会变：引文里的词仍然搜得到
    semantic = client.post("/api/search", json={"query": search_text, "mode": "semantic", "limit": 5}).json()["items"]
    assert semantic[0]["requirement"]["id"] == target["id"] and semantic[0]["score"] == pytest.approx(1.0, abs=1e-6)  # 用 _search_text(...) 检索：排第一，得分约等于 1
    # 重建索引与这次保存用的是同一个文本：重建之后向量逐字节不变
    assert client.post("/api/settings/embedding/reindex").status_code == 200 and index_of(target["id"]) == (stored["vector"], fts_content(search_text))


def test_review_fields_and_candidate_fields_saved_together_are_audited_separately(client):
    _, (plain, _, uncertain) = seed()
    saved = client.patch(f"/api/requirements/{plain['id']}", json={"owner": "王工", "compliance_status": "met", "category": "交付与验收"})
    assert saved.status_code == 200, saved.text
    assert audits(client, plain["id"], "requirement_updated") == [{"owner": "王工", "compliance_status": "met"}]  # 评审事件的格式不变
    assert audits(client, plain["id"], "candidate_edited") == [{"category": ["性能参数", "交付与验收"]}]
    # 带"需复核"标记的候选被人工修改：标记清掉，原因记进审计；候选事件的 detail 只有"字段: [旧值, 新值]"
    assert uncertain["needs_review"] is True and uncertain["review_reason"] == FLAG
    edited = client.patch(f"/api/requirements/{uncertain['id']}", json={"category": "服务与质保"})
    assert edited.status_code == 200 and edited.json()["requirement"]["needs_review"] is False
    assert audits(client, uncertain["id"], "candidate_edited") == [{"category": [uncertain["category"], "服务与质保"]}]
    assert audits(client, uncertain["id"], "requirement_updated") == [{"cleared_review": FLAG}]


# ---------- PATCH 的拒绝路径 ----------


@pytest.mark.parametrize("field, value", [("original_text", "改写过的原文"), ("block_ids", ["q9"]), ("page", 9), ("source", "rules"), ("model", "别的模型"), ("prompt_version", "extract-v1"), ("confidence", 0.9)])
def test_evidence_fields_cannot_be_changed_through_the_patch(client, field, value):
    _, (target, _, _) = seed()
    before = row_of(target["id"])
    for body in ({field: value}, {"category": "交付与验收", field: value}):  # 混在合法字段里也一样：整次请求被拒
        refused = client.patch(f"/api/requirements/{target['id']}", json=body)
        assert refused.status_code == 422 and isinstance(refused.json()["detail"], list)
        assert row_of(target["id"]) == before and actions(client, target["id"]) == []


@pytest.mark.parametrize("field, value", [("category", "消防"), ("discipline", "热管理"), ("risk", "critical"), ("risk_type", "未知风险")])
def test_labels_outside_the_taxonomy_are_refused_and_nothing_is_written(client, field, value):
    _, (target, _, _) = seed()
    before = row_of(target["id"])
    refused = client.patch(f"/api/requirements/{target['id']}", json={"risk_reason": "人工判断", field: value})
    assert refused.status_code == 422 and refused.json()["detail"] == f"标签不在标签集里：{field}={value}"
    assert row_of(target["id"]) == before and actions(client, target["id"]) == []


@pytest.mark.parametrize("body, reason", [
    ({"parameters": [{"name": "短路阻抗", "value": "12", "unit": "kA"}]}, "parameter_unit_not_in_source: kA"),
    ({"parameters": [{"name": "短路阻抗", "value": "36", "unit": "%"}]}, "parameter_number_not_in_source: 36"),
    ({"parameters": [{"name": "短路阻抗", "value": "12", "unit": "%", "tolerance": "± 1 %"}]}, "parameter_number_not_in_source: 1"),
    ({"parameters": [{"name": "短路阻抗", "value": "12", "unit": "%", "comparator": "~"}]}, "parameter_format_invalid: 短路阻抗"),
    ({"parameters": [{"name": "", "value": "12", "unit": "%"}]}, "parameter_format_invalid: "),
    ({"standards": [{"code": "GB 99999-2099"}]}, "standard_not_in_source: GB 99999-2099"),
    ({"standards": [{"code": "GB/T-99999"}]}, "standard_format_invalid: GB/T-99999"),
    ({"parameters": [{"name": "短路阻抗", "value": "12", "unit": "kA"}], "standards": [{"code": "GB 99999-2099"}]}, "parameter_unit_not_in_source: kA；standard_not_in_source: GB 99999-2099"),
    # 加严之后的同一组检查：不含数字的取值要能在原文找到；单位是完整的记号（原文写的是 kV 之类的别的记号时 V 不算）；标准号不能截短
    ({"parameters": [{"name": "相数", "value": "三相"}]}, "parameter_value_not_in_source: 三相"),
    ({"parameters": [{"name": "短路阻抗", "value": "12", "unit": "V"}]}, "parameter_unit_not_in_source: V"),
    ({"parameters": [{"name": "短路阻抗", "value": "12", "unit": "%", "tolerance": "± 5 kW"}]}, "parameter_unit_not_in_source: kW"),
    ({"standards": [{"code": "GB 1094"}]}, "standard_not_in_source: GB 1094"),
])
def test_parameters_and_standards_are_checked_against_the_cited_block(client, body, reason):
    """人工改的参数、标准号过与校验门相同的一组检查，对照的是这条需求所引块的全文。"""
    _, (_, target, _) = seed()
    before = row_of(target["id"])
    refused = client.patch(f"/api/requirements/{target['id']}", json={**body, "category": "交付与验收"})
    assert refused.status_code == 422 and refused.json()["detail"] == f"参数或标准号没有通过校验：{reason}"
    assert row_of(target["id"]) == before and actions(client, target["id"]) == []  # 什么都不写


def test_a_manual_comparator_contradicting_the_source_is_refused_like_a_model_output(client):
    """人工改的比较符同样不能与原文写明的方向相反：原文是"不少于 36 个月"，改成 <= 是 422、什么都不写；同方向的 >=、> 照常保存。"""
    bound = "质保期应不少于 36 个月。"
    document_id = str(uuid.uuid4())
    model = DocumentModel(filename="界限.txt", document_hash=document_id, pages=[Page(1)], blocks=[Block("w1", 1, 3, "paragraph", bound)])
    with transaction() as conn:
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model, parser_version, block_count, ocr_page_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (document_id, "界限.txt", ".txt", 10, document_id, "ready", 1, 0, now(), "[]", "", "", PARSER, 1, 0),
        )
        _store_blocks(conn, document_id, model)
    warranty = {"name": "质保期", "value": "36", "unit": "个月", "comparator": ">=", "tolerance": None}
    run_extraction(model.blocks, document_id, "llm", FakeLLM(lambda user: {"verdicts": verdicts_for(user), "requirements": [requirement("w1", bound, mandatory=True, modality="应", parameters=[warranty])]}), PARSER)
    with connect() as conn:
        item, = [entry for entry in list_requirements(conn) if entry["document_id"] == document_id]
    assert item["parameters"] == [warranty]
    url = f"/api/requirements/{item['id']}"
    for comparator in ("<=", "<"):
        refused = client.patch(url, json={"parameters": [{**warranty, "comparator": comparator}]})
        assert refused.status_code == 422 and refused.json()["detail"] == f"参数或标准号没有通过校验：parameter_comparator_not_in_source: {comparator}", comparator
    assert row_of(item["id"])["revision"] == item["revision"] and actions(client, item["id"]) == []
    saved = client.patch(url, json={"parameters": [{**warranty, "comparator": ">"}]})
    assert saved.status_code == 200 and saved.json()["requirement"]["parameters"] == [{**warranty, "comparator": ">"}]
    assert audits(client, item["id"], "candidate_edited") == [{"parameters": [[warranty], [{**warranty, "comparator": ">"}]]}]


def test_parameters_on_a_requirement_without_blocks_are_checked_against_its_original_text(client):
    """旧文档没有块：对照的是需求原文。"""
    identifier = str(uuid.uuid4())
    with transaction() as conn:
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("legacy-doc", "旧文档.txt", ".txt", 1, "legacy-sha256", "ready", 1, 1, now(), "[]", "", ""),
        )

        conn.execute(
            "INSERT INTO requirements(id, document_id, source_locator, original_text, normalized_text, category, discipline, mandatory, risk, extraction_method, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (identifier, "legacy-doc", "第 1 页", STANDARD_TEXT, STANDARD_TEXT, "性能参数", "电磁与损耗", 1, "medium", "规则候选 rules-v1", now(), now()),
        )
    refused = client.patch(f"/api/requirements/{identifier}", json={"standards": [{"code": "GB 99999-2099"}]})
    assert refused.status_code == 422 and refused.json()["detail"] == "参数或标准号没有通过校验：standard_not_in_source: GB 99999-2099"
    saved = client.patch(f"/api/requirements/{identifier}", json={"standards": [{"code": "GB 1094.1-2013"}], "parameters": [PARAMETER]})
    assert saved.status_code == 200 and saved.json()["requirement"]["standards"] == [STANDARD]


def test_an_approved_requirement_refuses_candidate_edits_but_still_takes_review_fields(client):
    _, (target, _, _) = seed()
    url = f"/api/requirements/{target['id']}"
    assert client.patch(url, json={"compliance_status": "met", "workflow_state": "approved"}).status_code == 200
    before = row_of(target["id"])
    refused = client.patch(url, json={"category": "交付与验收"})
    assert refused.status_code == 409 and refused.json()["detail"] == APPROVED_GUARD
    assert row_of(target["id"]) == before and actions(client, target["id"]) == ["requirement_updated"]
    # 与现值相同的候选字段先被忽略：已批准的需求上一次"什么都没改"的保存得到的是 400，不是 409
    unchanged = client.patch(url, json={"category": target["category"], "parameters": target["parameters"], "standards": target["standards"]})
    assert unchanged.status_code == 400 and unchanged.json()["detail"] == "没有需要保存的修改"
    saved = client.patch(url, json={"owner": "王工", "review_note": "已复核"})
    assert saved.status_code == 200, saved.text
    item = saved.json()["requirement"]
    assert (item["owner"], item["review_note"], item["category"], item["human_edited"], item["workflow_state"]) == ("王工", "已复核", target["category"], False, "approved")


@pytest.mark.parametrize("failure, name", [(httpx.HTTPError("Embedding 服务返回 503"), "HTTPError"), (ValueError("Embedding API 返回了零向量"), "ValueError")])
def test_when_the_vector_cannot_be_computed_nothing_is_saved(client, monkeypatch, failure, name):
    _, (target, _, _) = seed()
    before = (row_of(target["id"]), *index_of(target["id"]))

    def unavailable(self, texts):
        raise failure

    monkeypatch.setattr(LocalHashEmbedding, "embed", unavailable)
    refused = client.patch(f"/api/requirements/{target['id']}", json={"normalized_text": NEW_TEXT, "category": "交付与验收"})
    assert refused.status_code == 503 and refused.json()["detail"] == f"向量计算失败，修改没有保存：{name}"
    assert (row_of(target["id"]), *index_of(target["id"])) == before and actions(client, target["id"]) == []  # 文本、索引、向量、修订版本都不变


def test_a_candidate_edit_is_refused_if_the_requirement_is_approved_while_the_vector_is_computed(client, monkeypatch):
    """算向量的这段时间里评审员批准了它：这次候选修改不能落到已批准的需求上。"""
    _, (target, _, _) = seed()
    url = f"/api/requirements/{target['id']}"
    real = LocalHashEmbedding.embed

    def approve_first(self, texts):
        approved = client.patch(url, json={"compliance_status": "met", "workflow_state": "approved"})
        assert approved.status_code == 200, approved.text
        return real(self, texts)

    monkeypatch.setattr(LocalHashEmbedding, "embed", approve_first)
    refused = client.patch(url, json={"normalized_text": NEW_TEXT})
    assert refused.status_code == 409 and refused.json()["detail"] == APPROVED_GUARD
    with connect() as conn:
        stored = dict(conn.execute("SELECT normalized_text, workflow_state, human_edited, revision FROM requirements WHERE id = ?", (target["id"],)).fetchone())
    assert stored == {"normalized_text": OLD_TEXT, "workflow_state": "approved", "human_edited": 0, "revision": target["revision"] + 1}  # 只有评审员那一次批准
    assert actions(client, target["id"]) == ["requirement_updated"]


def test_a_patch_with_nothing_to_save_or_with_bad_values_is_refused(client):
    _, (target, _, _) = seed()
    url = f"/api/requirements/{target['id']}"
    for body in ({}, {"clear_review": False}):
        refused = client.patch(url, json=body)
        assert refused.status_code == 400 and refused.json()["detail"] == "没有需要保存的修改"
    assert client.patch(url, json={"workflow_state": "approved"}).status_code == 400  # 批准时符合性仍是 unknown
    blank = client.patch(url, json={"normalized_text": "   "})
    assert blank.status_code == 422 and blank.json()["detail"] == "规范化需求不能为空"
    for body in ({"normalized_text": ""}, {"normalized_text": "长" * 1001}, {"parameters": "12 %"}, {"mandatory": "也许"}, {"modality": "长" * 41}):
        refused = client.patch(url, json=body)
        assert refused.status_code == 422 and isinstance(refused.json()["detail"], list), body
    assert client.patch(url, json={"category": "不存在的分类"}).json()["detail"] == "标签不在标签集里：category=不存在的分类"
    assert row_of(target["id"])["revision"] == target["revision"] and actions(client, target["id"]) == []
    missing = client.patch(f"/api/requirements/{uuid.uuid4()}", json={"category": "交付与验收"})
    assert missing.status_code == 404 and missing.json()["detail"] == "需求不存在"
    assert client.post(f"/api/requirements/{uuid.uuid4()}/candidate/accept", json={}).json()["detail"] == "需求不存在"


def test_explicit_null_is_refused_for_every_field_except_the_two_nullable_ones(client):
    """不带字段才是"不修改"。显式的 null 除 modality、risk_reason（null 是它们"没有"的写法）之外一律 422，什么都不会写。

    改动之前 parameters、standards 的 null 会被当成一次人工修改写进库（*_json 列存着字面的 null，读出来不是数组，界面读 .length 会抛错），
    mandatory、normalized_text 的 null 则让接口以 500 结束。
    """
    _, (_, target, _) = seed()  # 带参数和标准号、强制表达是"应"的那条
    url = f"/api/requirements/{target['id']}"
    before = row_of(target["id"])
    nullable_lists = ("parameters", "standards")
    for field in ("compliance_status", "workflow_state", "owner", "review_note", "clear_review", "normalized_text", "category", "discipline", "mandatory", "risk", "risk_type", *nullable_lists):
        for value in ((None, [None]) if field in nullable_lists else (None,)):  # 列表里的元素是 null 同样不行
            refused = client.patch(url, json={field: value})
            assert refused.status_code == 422, (field, value)
            assert [item["loc"][:2] for item in refused.json()["detail"]] == [["body", field]], (field, value)  # 出错的位置指向这个字段（列表元素时再带下标）
    assert row_of(target["id"]) == before and actions(client, target["id"]) == []  # 被拒的请求什么都不写：没有人工修改标记，没有修订，没有审计
    saved = client.patch(url, json={"modality": None, "risk_reason": None})
    assert saved.status_code == 200, saved.text  # 可空字段的 null 表示"没有"
    assert (saved.json()["requirement"]["modality"], saved.json()["requirement"]["risk_reason"]) == (None, None)


def test_stored_parameters_always_have_all_five_keys_whatever_the_request_left_out(client):
    """人工修改写入的参数、标准号对象键齐全（与模型通道写入的形状一致），同一列里只有一种形状。
    请求里只带 name、value、unit 的参数，读回来是五个键的对象；不带 comparator、tolerance 不等于改掉了它们。"""
    _, (_, target, _) = seed()
    url = f"/api/requirements/{target['id']}"
    partial = {"name": "允许偏差", "value": "5", "unit": "%"}
    saved = client.patch(url, json={"parameters": [PARAMETER, partial]})
    assert saved.status_code == 200, saved.text
    assert saved.json()["requirement"]["parameters"] == [PARAMETER, {"name": "允许偏差", "value": "5", "unit": "%", "comparator": None, "tolerance": None}]
    with connect() as conn:
        stored = conn.execute("SELECT parameters_json FROM requirements WHERE id = ?", (target["id"],)).fetchone()[0]
        listed = {item["id"]: item for item in list_requirements(conn)}[target["id"]]
    assert json.loads(stored) == saved.json()["requirement"]["parameters"] and all(list(item) == ["name", "value", "unit", "comparator", "tolerance"] for item in json.loads(stored))
    assert listed["parameters"] == saved.json()["requirement"]["parameters"]  # 列表接口与详情接口读出来一致
    assert audits(client, target["id"], "candidate_edited") == [{"parameters": [[PARAMETER], [PARAMETER, {"name": "允许偏差", "value": "5", "unit": "%", "comparator": None, "tolerance": None}]]}]
    # 只差请求没带的键：不算修改。模型通道存的对象也是五个键，同一个值换一种写法不是一次人工修改。
    same = client.patch(url, json={"parameters": [PARAMETER, {**partial, "comparator": None, "tolerance": None}]})
    assert same.status_code == 400 and same.json()["detail"] == "没有需要保存的修改"
    assert audits(client, target["id"], "candidate_edited") == [{"parameters": [[PARAMETER], [PARAMETER, {"name": "允许偏差", "value": "5", "unit": "%", "comparator": None, "tolerance": None}]]}]


def test_a_stored_literal_null_is_read_as_an_empty_list(client):
    """改动之前写进去的字面 null（旧库里的脏数据）：读出来按空列表，接口不会返回 parameters: null。"""
    _, (plain, _, _) = seed()
    with connect() as conn:
        conn.execute("UPDATE requirements SET parameters_json = 'null', standards_json = 'null' WHERE id = ?", (plain["id"],))
        conn.execute("UPDATE requirement_suggestions SET parameters_json = 'null' WHERE requirement_id = ?", (plain["id"],))
        conn.commit()
    detail_item = detail(client, plain["id"])
    assert (detail_item["requirement"]["parameters"], detail_item["requirement"]["standards"]) == ([], [])
    assert (detail_item["suggestion"]["parameters"], detail_item["suggestion"]["standards"]) == ([], [])
    listed = {item["id"]: item for item in client.get("/api/requirements").json()["items"]}[plain["id"]]
    assert (listed["parameters"], listed["standards"]) == ([], [])


def test_the_rejection_reason_stays_reachable_after_many_more_saves(client):
    """驳回原因只存在审计里，而详情接口只回最近 20 条审计：所以详情总带着最近一条候选决定事件。

    这条需求之后再保存多少次，原因在接口里都取得到；补上的事件比前 20 条都旧，整个列表仍然从新到旧。没有决定事件的需求仍然只有 20 条。
    """
    _, (plain, structured, _) = seed()
    url = f"/api/requirements/{plain['id']}"
    assert client.post(f"{url}/candidate/reject", json={"reason": "条款有歧义，需澄清"}).status_code == 200
    for index in range(20):
        assert client.patch(url, json={"review_note": f"第 {index + 1} 次保存"}).status_code == 200
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_events WHERE requirement_id = ?", (plain["id"],)).fetchone()[0] == 21
    audits = detail(client, plain["id"])["audits"]
    assert [item["action"] for item in audits] == ["requirement_updated"] * 20 + ["candidate_rejected"]
    assert json.loads(audits[-1]["detail"]) == {"from": "pending", "to": "rejected", "reason": "条款有歧义，需澄清"}
    assert audits[-1]["created_at"] <= audits[-2]["created_at"] and set(audits[-1]) == {"action", "detail", "created_at"}  # 与其它审计事件同一个形状
    # 驳回 → 接受 → 再驳回之后又保存了很多次：接受和驳回各补最近的一条，原因取到的是最近那次驳回的
    assert client.patch(url, json={"workflow_state": "pending"}).status_code == 200
    assert client.post(f"{url}/candidate/accept", json={}).status_code == 200
    assert client.post(f"{url}/candidate/reject", json={"reason": "第二轮：仍有歧义"}).status_code == 200
    for index in range(25):
        assert client.patch(url, json={"review_note": f"又保存了 {index + 1} 次"}).status_code == 200
    audits = detail(client, plain["id"])["audits"]
    assert [item["action"] for item in audits] == ["requirement_updated"] * 20 + ["candidate_accepted", "candidate_rejected"]
    assert [json.loads(item["detail"])["reason"] for item in audits if item["action"] == "candidate_rejected"] == ["第二轮：仍有歧义"]
    assert json.loads(audits[-2]["detail"]) == {"from": "pending", "to": "in_review", "note": None}
    for index in range(25):  # 从来没有接受或驳回过的需求：还是只有最近 20 条
        assert client.patch(f"/api/requirements/{structured['id']}", json={"review_note": f"保存 {index + 1}"}).status_code == 200
    assert [item["action"] for item in detail(client, structured["id"])["audits"]] == ["requirement_updated"] * 20


def test_clearing_the_review_flag_on_an_unflagged_requirement_is_a_plain_save(client):
    """只带 clear_review、而需求没有标记：什么都不会清，按一次普通的保存处理（修订版本加 1，留一条评审事件）。"""
    _, (target, _, _) = seed()
    saved = client.patch(f"/api/requirements/{target['id']}", json={"clear_review": True})
    assert saved.status_code == 200, saved.text
    item = saved.json()["requirement"]
    assert (item["needs_review"], item["revision"], item["human_edited"]) == (False, target["revision"] + 1, False)
    assert audits(client, target["id"], "requirement_updated") == [{}]


# ---------- 接受 ----------


def test_accepting_a_candidate_moves_it_to_review_and_its_suggestions_to_accepted(client, clock):
    _, (plain, structured, uncertain) = seed(rerun=True)
    clock["now"] = "2026-12-11T08:00:00+00:00"
    url = f"/api/requirements/{uncertain['id']}/candidate/accept"
    assert decisions_of(uncertain["id"]) == [("pending", None)] * 2
    accepted = client.post(url, json={"note": "已核对原文"})
    assert accepted.status_code == 200, accepted.text
    item = accepted.json()["requirement"]
    assert (item["workflow_state"], item["needs_review"], item["revision"], item["review_note"]) == ("in_review", False, uncertain["revision"] + 1, "")  # 备注不覆盖评审意见
    assert audits(client, uncertain["id"], "candidate_accepted") == [{"from": "pending", "to": "in_review", "note": "已核对原文", "cleared_review": FLAG}]
    assert decisions_of(uncertain["id"]) == [("accepted", "2026-12-11T08:00:00+00:00")] * 2  # 重跑时挂上的第二条建议行也记上决定和时间
    assert detail(client, uncertain["id"])["suggestion"]["decision"] == "accepted"
    listed = {entry["id"]: entry for entry in client.get("/api/requirements").json()["items"]}
    assert (listed[uncertain["id"]]["workflow_state"], listed[uncertain["id"]]["needs_review"]) == ("in_review", False)
    clock["now"] = "2026-12-11T08:05:00+00:00"
    assert client.post(f"/api/requirements/{plain['id']}/candidate/accept", json={}).status_code == 200  # 空请求体
    assert audits(client, plain["id"], "candidate_accepted") == [{"from": "pending", "to": "in_review", "note": None}]  # 没有标记、没有备注
    assert decisions_of(plain["id"]) == [("accepted", "2026-12-11T08:05:00+00:00")] * 2
    # 评审中、已批准的不能再接受
    assert client.patch(f"/api/requirements/{structured['id']}", json={"compliance_status": "met", "workflow_state": "approved"}).status_code == 200
    for identifier, revision in ((uncertain["id"], item["revision"]), (plain["id"], plain["revision"] + 1), (structured["id"], structured["revision"] + 1)):
        again = client.post(f"/api/requirements/{identifier}/candidate/accept", json={})
        assert again.status_code == 409 and again.json()["detail"] == "候选已经接受过（评审中或已批准），无需再次接受"
        assert client.get(f"/api/requirements/{identifier}").json()["requirement"]["revision"] == revision
    assert audits(client, uncertain["id"], "candidate_accepted") == [{"from": "pending", "to": "in_review", "note": "已核对原文", "cleared_review": FLAG}]
    # 不带请求体、不是对象、带未声明的字段：422，什么都不写
    no_body = client.post(f"/api/requirements/{structured['id']}/candidate/accept")
    assert no_body.status_code == 422 and isinstance(no_body.json()["detail"], list)
    for body in (["备注"], {"reason": "原因"}, {"note": "长" * 2001}):
        refused = client.post(f"/api/requirements/{structured['id']}/candidate/accept", json=body)
        assert refused.status_code == 422 and isinstance(refused.json()["detail"], list), body
    assert actions(client, structured["id"]) == ["requirement_updated"]


def test_a_rejected_candidate_can_be_accepted_again(client, clock):
    _, (target, _, _) = seed()
    url = f"/api/requirements/{target['id']}"
    assert client.post(f"{url}/candidate/reject", json={"reason": "不属于本包"}).status_code == 200
    clock["now"] = "2026-12-11T09:00:00+00:00"
    accepted = client.post(f"{url}/candidate/accept", json={})
    assert accepted.status_code == 200 and accepted.json()["requirement"]["workflow_state"] == "in_review"
    assert audits(client, target["id"], "candidate_accepted") == [{"from": "rejected", "to": "in_review", "note": None}]
    assert decisions_of(target["id"]) == [("accepted", "2026-12-11T09:00:00+00:00")]


# ---------- 驳回 ----------


def test_rejecting_a_candidate_requires_a_reason_and_moves_its_suggestions_to_rejected(client, clock):
    _, (plain, structured, uncertain) = seed(rerun=True)
    url = f"/api/requirements/{plain['id']}/candidate/reject"
    for body in ({"reason": "   "}, {"reason": ""}, {}, {"reason": None}):
        refused = client.post(url, json=body)
        assert refused.status_code == 422, body
        if "reason" in body and body["reason"] is not None:
            assert refused.json()["detail"] == "驳回候选必须填写原因"
    assert client.patch(f"/api/requirements/{plain['id']}", json={"workflow_state": "rejected"}).status_code == 422  # 驳回必须走驳回操作
    assert client.patch(f"/api/requirements/{plain['id']}", json={"workflow_state": "rejected"}).json()["detail"] == REJECT_GUARD
    assert row_of(plain["id"])["workflow_state"] == "pending" and actions(client, plain["id"]) == []  # 被拒的请求什么都不写
    clock["now"] = "2026-12-11T08:10:00+00:00"
    rejected = client.post(url, json={"reason": "  不属于本包供货范围  "})
    assert rejected.status_code == 200, rejected.text
    item = rejected.json()["requirement"]
    assert (item["workflow_state"], item["needs_review"], item["revision"]) == ("rejected", False, plain["revision"] + 1)
    assert audits(client, plain["id"], "candidate_rejected") == [{"from": "pending", "to": "rejected", "reason": "不属于本包供货范围"}]
    assert decisions_of(plain["id"]) == [("rejected", "2026-12-11T08:10:00+00:00")] * 2
    saved = client.patch(f"/api/requirements/{plain['id']}", json={"review_note": "等澄清后重新接受", "compliance_status": "gap"})  # 已经是已驳回的：评审字段照常保存
    assert saved.status_code == 200 and saved.json()["requirement"]["workflow_state"] == "rejected"
    assert decisions_of(plain["id"]) == [("rejected", "2026-12-11T08:10:00+00:00")] * 2
    # 带"需复核"标记的候选直接驳回：标记清掉并记进审计，需求行上的原因留着
    clock["now"] = "2026-12-11T08:20:00+00:00"
    flagged = client.post(f"/api/requirements/{uncertain['id']}/candidate/reject", json={"reason": "条款有歧义"})
    assert flagged.status_code == 200 and flagged.json()["requirement"]["needs_review"] is False
    assert audits(client, uncertain["id"], "candidate_rejected") == [{"from": "pending", "to": "rejected", "reason": "条款有歧义", "cleared_review": FLAG}]
    assert flagged.json()["requirement"]["review_reason"] == FLAG and decisions_of(uncertain["id"]) == [("rejected", "2026-12-11T08:20:00+00:00")] * 2
    # 评审中的也能驳回
    assert client.post(f"/api/requirements/{plain['id']}/candidate/accept", json={}).status_code == 200 and client.get(f"/api/requirements/{plain['id']}").json()["requirement"]["workflow_state"] == "in_review"
    clock["now"] = "2026-12-11T08:30:00+00:00"
    from_review = client.post(url, json={"reason": "澄清后仍有歧义"})
    assert from_review.status_code == 200, from_review.text
    assert audits(client, plain["id"], "candidate_rejected") == [
        {"from": "in_review", "to": "rejected", "reason": "澄清后仍有歧义"}, {"from": "pending", "to": "rejected", "reason": "不属于本包供货范围"},
    ]  # 详情接口的审计新的在前
    assert decisions_of(plain["id"]) == [("rejected", "2026-12-11T08:30:00+00:00")] * 2
    # 已批准的不能驳回
    assert client.patch(f"/api/requirements/{structured['id']}", json={"compliance_status": "met", "workflow_state": "approved"}).status_code == 200
    refused = client.post(f"/api/requirements/{structured['id']}/candidate/reject", json={"reason": "不该批准"})
    assert refused.status_code == 409 and refused.json()["detail"] == "需求已批准，不能驳回：请先把工作流状态改回评审中"
    assert client.get(f"/api/requirements/{structured['id']}").json()["requirement"]["workflow_state"] == "approved" and actions(client, structured["id"]) == ["requirement_updated"]
    too_long = client.post(f"/api/requirements/{structured['id']}/candidate/reject", json={"reason": "长" * 501})
    assert too_long.status_code == 422 and isinstance(too_long.json()["detail"], list)
    missing = client.post(f"/api/requirements/{uuid.uuid4()}/candidate/reject", json={"reason": "原因"})
    assert missing.status_code == 404 and missing.json()["detail"] == "需求不存在"


# ---------- 往返 ----------


def test_accepting_and_rejecting_go_back_and_forth_and_the_suggestions_follow_every_time(client, clock):
    """决定同步不能只改"仍是待定"的行：接受之后建议行已是接受，再驳回时它必须跟着改成驳回，否则需求驳回了、建议行还挂着接受。"""
    _, (target, _, _) = seed(rerun=True)
    url = f"/api/requirements/{target['id']}"
    times = iter(f"2026-12-11T{hour:02d}:00:00+00:00" for hour in range(9, 19))

    def tick() -> str:
        clock["now"] = next(times)
        return clock["now"]

    assert decisions_of(target["id"]) == [("pending", None)] * 2
    accepted_at = tick()
    assert client.post(f"{url}/candidate/accept", json={}).status_code == 200
    assert client.get(url).json()["requirement"]["workflow_state"] == "in_review" and decisions_of(target["id"]) == [("accepted", accepted_at)] * 2
    rejected_at = tick()
    assert client.post(f"{url}/candidate/reject", json={"reason": "第一轮：不属于本包"}).status_code == 200
    assert client.get(url).json()["requirement"]["workflow_state"] == "rejected" and decisions_of(target["id"]) == [("rejected", rejected_at)] * 2  # decided_at 换成驳回的时间
    accepted_again = tick()
    assert client.post(f"{url}/candidate/accept", json={}).status_code == 200
    assert client.get(url).json()["requirement"]["workflow_state"] == "in_review" and decisions_of(target["id"]) == [("accepted", accepted_again)] * 2  # 再接受：换回接受的时间
    back_at = tick()
    assert client.patch(url, json={"workflow_state": "pending"}).status_code == 200  # 评审表单把需求改回待评审
    assert client.get(url).json()["requirement"]["workflow_state"] == "pending" and decisions_of(target["id"]) == [("pending", None)] * 2  # 建议行回到待定，decided_at 清空
    before = suggestions_of(target["id"])
    tick()
    saved = client.patch(url, json={"review_note": "再看一遍", "compliance_status": "partial", "owner": "李工"})  # 状态没变的保存
    assert saved.status_code == 200 and suggestions_of(target["id"]) == before  # 不改动任何建议行，decided_at 也不变
    approved_at = tick()
    assert client.patch(url, json={"compliance_status": "met", "workflow_state": "approved"}).status_code == 200
    assert decisions_of(target["id"]) == [("accepted", approved_at)] * 2  # 评审表单批准：建议行跟着变成接受，记下这次的时间
    tick()
    assert client.patch(url, json={"workflow_state": "in_review"}).status_code == 200
    assert decisions_of(target["id"]) == [("accepted", approved_at)] * 2  # 决定没变（评审中和已批准都是接受）：建议行不动，时间不换
    rejected_again = tick()
    assert client.post(f"{url}/candidate/reject", json={"reason": "第二轮：条款有歧义"}).status_code == 200
    assert decisions_of(target["id"]) == [("rejected", rejected_again)] * 2
    tick()
    assert client.patch(url, json={"workflow_state": "pending"}).status_code == 200 and decisions_of(target["id"]) == [("pending", None)] * 2
    assert [audit["reason"] for audit in audits(client, target["id"], "candidate_rejected")] == ["第二轮：条款有歧义", "第一轮：不属于本包"]  # 历次决定的原因都在审计里（新的在前）
