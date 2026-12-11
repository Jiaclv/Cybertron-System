from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient

import server.jobs as jobs_module
from server import jobs
from server.db import connect, init_database, list_requirements, list_runs, list_suggestions, now, transaction
from server.jobs import AnalysisError
from server.llm.base import LLMError
from server.main import app
from server.services.document_model import Block, DocumentModel, Page
from server.services.documents import _store_blocks
from server.services.extraction_runs import blocks_from_rows, run_extraction
from fakes import FakeLLM, requirement, unit_blocks, verdicts_for

PARSER = "docmodel-v1"


def assert_nothing_was_written(document_id: str) -> None:
    """失败不写任何表：需求、建议、运行记录、块判定都没有这个文档的行。"""
    with connect() as conn:
        assert list_requirements(conn) == [] and list_suggestions(conn, document_id) == [] and list_runs(conn, document_id) == []
        assert conn.execute("SELECT COUNT(*) FROM block_verdicts").fetchone()[0] == 0


@pytest.fixture()
def document_id(tmp_path, monkeypatch):
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "runs.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    init_database()
    identifier = str(uuid.uuid4())
    with transaction() as conn:
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (identifier, "spec.txt", ".txt", 10, "abc123", "ready", 1, 0, now(), "[]", "", ""),
        )
    return identifier


BLOCKS = [
    Block("p1", 1, 3, "paragraph", "投标人应提供型式试验报告。卖方应提供备品备件清单。"),
    Block("p2", 2, 3, "paragraph", "质保期不得低于 24 个月。"),
    Block("p3", 3, 3, "paragraph", "额定容量：240 MVA"),
]
SCRIPT = lambda user: {"verdicts": verdicts_for(user), "requirements": [requirement("p1", "投标人应提供型式试验报告。"), requirement("p3", "额定容量：240 MVA")]}  # noqa: E731
FAILING = lambda user: (_ for _ in ()).throw(LLMError("模型服务返回 503"))  # noqa: E731


def test_rules_mode_creates_rule_candidates(document_id):
    run = run_extraction(BLOCKS, document_id, "rules", None, PARSER)
    assert run["mode"] == "rules" and run["requirements_created"] == 3
    assert run["stats"]["verdicts"] == {"rule_hit": 2, "no_rule_hit": 1}
    with connect() as conn:
        items = list_requirements(conn)
    assert all(item["source"] == "rules" and item["needs_review"] is False and item["block_ids"] for item in items)
    index_of = {block.block_id: block.index for block in BLOCKS}
    assert all(item["source_locator"] == f"第 3 页 · 块 {index_of[item['block_ids'][0]]}" for item in items)


def test_hybrid_adds_uncovered_rule_fragments_for_review(document_id):
    run = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(SCRIPT), PARSER)
    stats = run["stats"]
    assert run["mode"] == "hybrid" and stats["llm_accepted"] == 2 and stats["needs_review"] == 2 and stats["requirements_created"] == 4
    assert stats["verdicts"] == {"requirement": 3} and stats["units"] == 1 and stats["llm_calls"] == 1
    with connect() as conn:
        items = list_requirements(conn)
    flagged = [item for item in items if item["needs_review"]]
    assert sorted(item["original_text"] for item in flagged) == ["卖方应提供备品备件清单。", "质保期不得低于 24 个月。"]
    assert all("LLM 未覆盖" in item["extraction_method"] and item["review_reason"] for item in flagged)
    llm_items = [item for item in items if item["source"] == "llm"]
    assert len(llm_items) == 2 and all(item["model"] == "fake-model" and item["prompt_version"] == "extract-v2" for item in llm_items)


def test_llm_mode_only_counts_uncovered_rule_hits(document_id):
    run = run_extraction(BLOCKS, document_id, "llm", FakeLLM(SCRIPT), PARSER)
    stats = run["stats"]
    assert stats["requirements_created"] == 2 and stats["needs_review"] == 0 and stats["rule_hits_ignored"] == 2
    assert stats["rule_hits_uncovered_blocks"] == ["p2"]
    with connect() as conn:
        assert all(item["source"] == "llm" for item in list_requirements(conn))


def requirements_of(document_id: str) -> list[dict]:
    with connect() as conn:
        return [item for item in list_requirements(conn) if item["document_id"] == document_id]


def suggestions_of(document_id: str) -> list[dict]:
    with connect() as conn:
        return list_suggestions(conn, document_id)


def requirement_row(requirement_id: str) -> dict:
    """需求行的全部列（不含接口做的类型转换）：用来逐列比较重跑前后有没有被改动。"""
    with connect() as conn:
        return dict(conn.execute("SELECT * FROM requirements WHERE id = ?", (requirement_id,)).fetchone())


def add_block_document(name: str = "spec.txt", blocks=None) -> str:
    """在接口夹具的库里再放一份文档和它的块（默认内容同 BLOCKS）：接口和任务都能用它。"""
    blocks = BLOCKS if blocks is None else blocks
    identifier = str(uuid.uuid4())
    model = DocumentModel(filename=name, document_hash=identifier, pages=[Page(1)], blocks=blocks)
    with transaction() as conn:
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model, parser_version, block_count, ocr_page_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (identifier, name, ".txt", 10, identifier, "ready", 1, 0, now(), "[]", "", "", PARSER, len(model.blocks), 0),
        )
        _store_blocks(conn, identifier, model)
    return identifier


def test_rerun_never_touches_human_review_or_edited_candidates_and_aligns_suggestions(client):
    """重跑只新增候选。已批准的需求一字不变；人工用 PATCH 改过的候选字段（文本、标签、参数）和 human_edited 保持人工改过的值。

    重跑新建的建议行按运行对齐决定：关联需求已决定的继承它的决定（不另记时间），关联待评审需求的不动，被校验门拒收的行（没有关联需求）不动。
    """
    document_id = add_block_document()
    first = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(SCRIPT), PARSER)
    by_text = {item["original_text"]: item for item in requirements_of(document_id)}
    approved_id, edited_id = by_text["投标人应提供型式试验报告。"]["id"], by_text["额定容量：240 MVA"]["id"]
    with transaction() as conn:
        conn.execute("UPDATE requirements SET compliance_status = 'met', workflow_state = 'approved', revision = 5, review_note = 'ok' WHERE id = ?", (approved_id,))
    saved = client.patch(f"/api/requirements/{edited_id}", json={
        "normalized_text": "额定容量为 240 MVA。", "category": "交付与验收", "discipline": "总体与方案", "risk": "medium", "risk_type": "性能与成本", "risk_reason": "人工判断：影响交付",
        "parameters": [{"name": "额定容量", "value": "240", "unit": "MVA", "comparator": "=", "tolerance": None}],
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["requirement"]["human_edited"] is True
    rows_before = {item["id"]: requirement_row(item["id"]) for item in requirements_of(document_id)}
    second = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(SCRIPT), PARSER)
    assert second["run_id"] != first["run_id"]
    assert second["stats"]["requirements_created"] == 0 and second["stats"]["duplicates_existing"] == first["stats"]["requirements_created"]
    assert {item["id"]: requirement_row(item["id"]) for item in requirements_of(document_id)} == rows_before  # 重跑没有动任何一条需求
    kept = next(item for item in requirements_of(document_id) if item["id"] == edited_id)
    assert (kept["normalized_text"], kept["category"], kept["discipline"], kept["risk"], kept["human_edited"], kept["revision"]) == ("额定容量为 240 MVA。", "交付与验收", "总体与方案", "medium", True, 2)
    assert kept["parameters"] == [{"name": "额定容量", "value": "240", "unit": "MVA", "comparator": "=", "tolerance": None}]
    approved = next(item for item in requirements_of(document_id) if item["id"] == approved_id)
    assert (approved["compliance_status"], approved["workflow_state"], approved["revision"], approved["review_note"]) == ("met", "approved", 5, "ok")
    assert len(requirements_of(document_id)) == first["stats"]["requirements_created"]
    run_ids = {first["run_id"], second["run_id"]}
    with connect() as conn:
        assert [item["mode"] for item in list_runs(conn, document_id)] == ["hybrid", "hybrid"]
        audits = [json.loads(row[0]) for row in conn.execute("SELECT detail FROM audit_events WHERE action = 'extraction_run'")]
        assert [item["run_id"] for item in audits if item["run_id"] in run_ids] == [first["run_id"], second["run_id"]]
        document = conn.execute("SELECT requirement_count, last_run_id FROM documents WHERE id = ?", (document_id,)).fetchone()
    assert document["requirement_count"] == first["stats"]["requirements_created"] and document["last_run_id"] == second["run_id"]
    # 重跑新建的建议行按运行对齐：关联需求已批准的继承"接受"（不另记时间），关联待评审需求的不动
    linked = [item for item in suggestions_of(document_id) if item["run_id"] == second["run_id"]]
    assert len(linked) == second["stats"]["duplicates_existing"] and all(item["requirement_id"] for item in linked)
    assert all(item["decision"] == ("accepted" if item["requirement_id"] == approved_id else "pending") and item["decided_at"] is None for item in linked)
    assert [item["requirement_id"] for item in linked if item["decision"] == "accepted"] == [approved_id]
    listed = client.get(f"/api/documents/{document_id}/suggestions").json()["items"]
    assert {item["decision"] for item in listed} == {"accepted", "pending"} and all(item["decided_at"] is None for item in listed)

    def forged(user: str) -> dict:  # 模型多给一条数值和单位都不在原文里的建议：被校验门拒收
        return {"verdicts": verdicts_for(user), "requirements": [*SCRIPT(user)["requirements"], requirement("p1", "投标人应提供型式试验报告。", parameters=[{"name": "报告份数", "value": "1", "unit": "份"}])]}

    third = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(forged), PARSER)
    assert third["stats"]["llm_rejected"] == 1 and third["stats"]["rejected_by_reason"] == {"parameter_number_not_in_source": 1}  # 统计按第一条原因计
    assert {item["id"]: requirement_row(item["id"]) for item in requirements_of(document_id)} == rows_before
    latest = [item for item in suggestions_of(document_id) if item["run_id"] == third["run_id"]]
    gate_rejected = [item for item in latest if item["validation_status"] == "rejected"]
    assert len(gate_rejected) == 1 and (gate_rejected[0]["decision"], gate_rejected[0]["decided_at"], gate_rejected[0]["requirement_id"]) == ("pending", None, None)
    assert gate_rejected[0]["validation_errors"] == ["parameter_number_not_in_source: 1", "parameter_unit_not_in_source: 份"]
    assert gate_rejected[0]["parameters"] == [{"name": "报告份数", "value": "1", "unit": "份", "comparator": None, "tolerance": None}]  # 被拒的参数一并落库备查
    accepted = [item for item in latest if item["validation_status"] == "accepted"]
    assert len(accepted) == 4 and all(item["decision"] == ("accepted" if item["requirement_id"] == approved_id else "pending") and item["decided_at"] is None for item in accepted)


STRUCTURED_BLOCKS = [Block("s1", 1, 3, "paragraph", "变压器应按 GB 1094.1-2013 执行。短路阻抗：12 %（允许偏差 ± 5 %）。")]
PARAMETER = {"name": "短路阻抗", "value": "12", "unit": "%", "comparator": "=", "tolerance": "± 5 %"}
STANDARD = {"code": "GB 1094.1-2013"}
REASON = "原文没有说明试验的条件"


def test_structured_fields_are_stored_and_uncertain_candidates_carry_the_review_flag(client):
    """参数、标准号、不确定原因随候选落库并能从接口读回；模型标注不确定的候选带"需复核"标记；新写入的候选 confidence 是空。
    被校验门拒收的建议行保留伪造的参数、标准号和原因码。"""
    document_id = add_block_document("标准.txt")
    script = lambda user: {"verdicts": verdicts_for(user), "requirements": [  # noqa: E731
        requirement("s1", "变压器应按 GB 1094.1-2013 执行。", text="变压器应按 GB 1094.1-2013 执行短路阻抗试验。", mandatory=True, modality="应", risk="medium", risk_reason="参数偏差影响验收",
                    parameters=[PARAMETER], standards=[STANDARD], uncertainty_reason=REASON),
        requirement("s1", "短路阻抗：12 %（允许偏差 ± 5 %）。", parameters=[{**PARAMETER, "unit": "kA"}]),  # 伪造的单位
        requirement("s1", "变压器应按 GB 1094.1-2013 执行。", standards=[{"code": "GB 99999-2099"}]),  # 伪造的标准号
    ]}
    run = run_extraction(STRUCTURED_BLOCKS, document_id, "llm", FakeLLM(script), PARSER)
    assert (run["stats"]["llm_accepted"], run["stats"]["llm_rejected"], run["stats"]["needs_review"], run["stats"]["requirements_created"]) == (1, 2, 1, 1)
    assert run["stats"]["rejected_by_reason"] == {"parameter_unit_not_in_source": 1, "standard_not_in_source": 1}
    item, = requirements_of(document_id)
    assert item["needs_review"] is True and item["review_reason"] == f"模型标注不确定：{REASON}"
    assert (item["parameters"], item["standards"], item["uncertainty_reason"]) == ([PARAMETER], [STANDARD], REASON)
    assert (item["confidence"], item["human_edited"], item["mandatory"], item["modality"]) == (None, False, True, "应")
    detail = client.get(f"/api/requirements/{item['id']}").json()
    assert detail["requirement"] == item
    assert {key: detail["requirement"][key] for key in ("parameters", "standards", "uncertainty_reason", "needs_review", "review_reason", "human_edited", "confidence")} == {
        "parameters": [PARAMETER], "standards": [STANDARD], "uncertainty_reason": REASON, "needs_review": True, "review_reason": f"模型标注不确定：{REASON}", "human_edited": False, "confidence": None,
    }
    flagged = client.get("/api/requirements", params={"needs_review": "true"}).json()["items"]  # 自然进入"仅看需复核"的筛选
    assert item["id"] in {entry["id"] for entry in flagged}
    accepted = [entry for entry in suggestions_of(document_id) if entry["validation_status"] == "accepted"]
    rejected = [entry for entry in suggestions_of(document_id) if entry["validation_status"] == "rejected"]
    assert len(accepted) == 1 and (accepted[0]["requirement_id"], accepted[0]["uncertainty_reason"], accepted[0]["needs_review"], accepted[0]["decision"], accepted[0]["decided_at"]) == (item["id"], REASON, True, "pending", None)
    assert (accepted[0]["parameters"], accepted[0]["standards"], accepted[0]["confidence"]) == ([PARAMETER], [STANDARD], None)
    assert sorted((entry["validation_errors"], entry["parameters"], entry["standards"], entry["uncertainty_reason"], entry["requirement_id"], entry["decision"]) for entry in rejected) == sorted([
        (["parameter_unit_not_in_source: kA"], [{**PARAMETER, "unit": "kA"}], [], None, None, "pending"),
        (["standard_not_in_source: GB 99999-2099"], [], [{"code": "GB 99999-2099"}], None, None, "pending"),
    ])
    assert client.get(f"/api/documents/{document_id}").json()["requirements"][0]["parameters"] == [PARAMETER]


SENTENCE_A = "投标人应提供完整的型式试验报告。"
SENTENCE_B = "质保期应不少于 36 个月。"
SENTENCE_C = "卖方应提供备品备件清单。"
STORY_BLOCKS = [Block("s1", 1, 3, "paragraph", SENTENCE_A + SENTENCE_B + SENTENCE_C)]
WIDER_QUOTES = lambda user: {"verdicts": verdicts_for(user), "requirements": [  # noqa: E731 - 模型引用的范围比一句话大
    requirement("s1", SENTENCE_A + SENTENCE_B, text=SENTENCE_B),
    requirement("s1", SENTENCE_A + SENTENCE_B + SENTENCE_C, text=SENTENCE_A),
    requirement("s1", SENTENCE_B + SENTENCE_C, text=SENTENCE_C, uncertainty_reason="原文没有写明清单的范围"),
]}


def test_a_sentence_coming_back_with_a_wider_quote_is_added_with_a_review_flag_and_its_history(client):
    """重跑只按引文去重。引文范围一变（例如模型引用了整个块），同一句话去重不上，会作为一条新的待评审候选再出现一次。

    去留由人判断：新候选照常新增，但带着"需复核"标记，原因里写明它与此前哪条需求文本相同（驳回过的、已批准或评审中的、待评审的各有说法）；
    已有需求一字不变；引文没变的重复候选不带这个标记。
    """
    document_id = add_block_document("三句话.txt", STORY_BLOCKS)
    first = run_extraction(STORY_BLOCKS, document_id, "rules", None, PARSER)
    assert first["stats"]["requirements_created"] == 3
    by_text = {item["original_text"]: item for item in requirements_of(document_id)}
    approved_id, rejected_id = by_text[SENTENCE_A]["id"], by_text[SENTENCE_B]["id"]
    assert client.patch(f"/api/requirements/{approved_id}", json={"compliance_status": "met", "workflow_state": "approved"}).status_code == 200
    assert client.post(f"/api/requirements/{rejected_id}/candidate/reject", json={"reason": "不属于本包"}).status_code == 200
    before = {item["id"]: requirement_row(item["id"]) for item in requirements_of(document_id)}
    second = run_extraction(STORY_BLOCKS, document_id, "hybrid", FakeLLM(WIDER_QUOTES), PARSER)
    assert (second["stats"]["requirements_created"], second["stats"]["duplicates_existing"], second["stats"]["llm_accepted"], second["stats"]["rule_candidates_added"]) == (3, 0, 3, 0)
    assert second["stats"]["needs_review"] == 3
    added = {(item["original_text"], item["normalized_text"]): item for item in requirements_of(document_id) if item["source"] == "llm"}
    assert set(added) == {(SENTENCE_A + SENTENCE_B, SENTENCE_B), (SENTENCE_A + SENTENCE_B + SENTENCE_C, SENTENCE_A), (SENTENCE_B + SENTENCE_C, SENTENCE_C)}
    assert added[(SENTENCE_A + SENTENCE_B, SENTENCE_B)]["review_reason"] == "与此前已驳回的候选文本相同，只是引文不同：请确认是否确实要新增"
    assert added[(SENTENCE_A + SENTENCE_B + SENTENCE_C, SENTENCE_A)]["review_reason"] == "文本与已批准或评审中的需求相同，只是引文不同：请确认是否重复"
    assert added[(SENTENCE_B + SENTENCE_C, SENTENCE_C)]["review_reason"] == "模型标注不确定：原文没有写明清单的范围；文本与已有待评审候选相同，只是引文不同：请确认是否重复"
    assert all(item["needs_review"] is True and (item["workflow_state"], item["human_edited"]) == ("pending", False) for item in added.values())
    assert {item["id"]: requirement_row(item["id"]) for item in requirements_of(document_id) if item["source"] == "rules"} == before  # 已有的三条一字不变
    assert {item["id"] for item in client.get("/api/requirements", params={"needs_review": "true"}).json()["items"]} == {item["id"] for item in added.values()}  # 进入"仅看需复核"
    linked = [item for item in suggestions_of(document_id) if item["run_id"] == second["run_id"] and item["validation_status"] == "accepted"]
    assert sorted(item["review_reason"] for item in linked) == sorted(item["review_reason"] for item in added.values()) and all(item["decision"] == "pending" for item in linked)
    with connect() as conn:
        audit = [json.loads(row[0]) for row in conn.execute("SELECT detail FROM audit_events WHERE action = 'extraction_run' AND detail LIKE '%\"needs_review\": 3%'")]
    assert len(audit) == 1 and audit[0]["run_id"] == second["run_id"]
    # 再跑一次同样的输出：三条都挂到上一轮新增的需求上，不新增，也不打这个标记
    third = run_extraction(STORY_BLOCKS, document_id, "hybrid", FakeLLM(WIDER_QUOTES), PARSER)
    assert (third["stats"]["requirements_created"], third["stats"]["duplicates_existing"], third["stats"]["needs_review"]) == (0, 3, 0)
    assert len(requirements_of(document_id)) == 6


def test_safety_net_flags_existing_pending_candidates_but_not_reviewed_ones(document_id):
    run_extraction(BLOCKS, document_id, "rules", None, PARSER)
    with transaction() as conn:
        conn.execute("UPDATE requirements SET workflow_state = 'approved', compliance_status = 'met' WHERE original_text = ?", ("质保期不得低于 24 个月。",))
    run = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(SCRIPT), PARSER)
    assert run["stats"]["duplicates_existing"] == 3 and run["stats"]["requirements_created"] == 1
    assert run["stats"]["needs_review_flagged_existing"] == 1
    with connect() as conn:
        items = {item["original_text"]: item for item in list_requirements(conn)}
    flagged = items["卖方应提供备品备件清单。"]
    assert flagged["needs_review"] is True and "LLM 未抽取" in flagged["review_reason"]
    reviewed = items["质保期不得低于 24 个月。"]
    assert reviewed["needs_review"] is False and (reviewed["workflow_state"], reviewed["compliance_status"]) == ("approved", "met")
    assert items["投标人应提供型式试验报告。"]["needs_review"] is False


def test_same_quote_claims_existing_once_and_split_requirements_are_kept(document_id):
    run_extraction(BLOCKS, document_id, "rules", None, PARSER)
    split_script = lambda user: {"verdicts": verdicts_for(user), "requirements": [requirement("p1", "投标人应提供型式试验报告。"), requirement("p1", "投标人应提供型式试验报告。", text="投标人须提交完整的型式试验报告。")]}  # noqa: E731
    run = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(split_script), PARSER)
    assert run["stats"]["llm_accepted"] == 2 and run["stats"]["requirements_created"] == 1 and run["stats"]["duplicates_existing"] == 3
    with connect() as conn:
        items = list_requirements(conn)
        linked = [item for item in list_suggestions(conn, document_id) if item["run_id"] == run["run_id"] and item["source"] == "llm"]
    assert [item["original_text"] for item in items].count("投标人应提供型式试验报告。") == 2
    assert len(linked) == 2 and len({item["requirement_id"] for item in linked}) == 2


def test_safety_net_block_verdict_is_recorded(document_id):
    def script(user: str) -> dict:
        verdicts = [{"block_id": block_id, "verdict": "not_requirement" if block_id == "p2" else "requirement"} for block_id in unit_blocks(user)]
        return {"verdicts": verdicts, "requirements": [requirement("p1", "投标人应提供型式试验报告。"), requirement("p3", "额定容量：240 MVA")]}

    run = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(script), PARSER)
    with connect() as conn:
        verdicts = {row["block_id"]: row["verdict"] for row in conn.execute("SELECT block_id, verdict FROM block_verdicts WHERE run_id = ?", (run["run_id"],))}
    assert verdicts == {"p1": "requirement", "p2": "rule_hit_uncovered", "p3": "requirement"}


def test_rejections_are_persisted_with_reasons(document_id):
    script = lambda user: {"verdicts": verdicts_for(user), "requirements": [requirement("p1", "投标人应提供例行试验报告。", mandatory=True, modality="应")]}  # noqa: E731
    run = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(script), PARSER)
    assert run["stats"]["llm_rejected"] == 1 and run["stats"]["rejected_by_reason"] == {"quote_not_in_source": 1}
    with connect() as conn:
        rejected = list_suggestions(conn, document_id, "rejected")
    assert len(rejected) == 1 and rejected[0]["validation_errors"] == ["quote_not_in_source"] and rejected[0]["requirement_id"] is None
    with connect() as conn:
        assert all("例行试验报告" not in item["original_text"] for item in list_requirements(conn))


def test_llm_mode_without_a_model_fails_instead_of_falling_back_to_rules(document_id):
    with pytest.raises(AnalysisError) as excinfo:
        run_extraction(BLOCKS, document_id, "llm", None, PARSER)
    assert (excinfo.value.code, excinfo.value.message) == ("llm_not_configured", jobs.NOT_CONFIGURED_JOB)
    assert_nothing_was_written(document_id)  # 没有退回规则通道：规则命中的句子也没有变成候选


@pytest.mark.parametrize("mode", ["llm", "hybrid"])
def test_when_every_unit_fails_the_whole_run_fails_in_both_modes(document_id, mode):
    with pytest.raises(AnalysisError) as excinfo:
        run_extraction(BLOCKS, document_id, mode, FakeLLM(FAILING), PARSER)
    assert (excinfo.value.code, excinfo.value.message) == ("llm_call_failed", "第 1 个单元调用失败：模型服务返回 503")
    assert_nothing_was_written(document_id)  # llm 和 hybrid 一视同仁：不写失败的运行记录，也没有规则候选


def partial_script(user: str) -> dict:
    """p2 所在的片段调用失败，其余片段正常返回。"""
    if "p2" in unit_blocks(user):
        raise LLMError("连接模型服务失败：ReadTimeout")
    return api_script(user)


def test_one_failed_unit_fails_the_whole_run_and_keeps_no_partial_results(document_id, monkeypatch):
    """任何一个单元调用失败，整次失败：其余单元的模型结果不落库，也不剩规则候选。付过费的用量记在任务和调用记录上（见 test_jobs）。"""
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")  # 三个块各成一个单元
    with pytest.raises(AnalysisError) as excinfo:
        run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(partial_script), PARSER)
    assert (excinfo.value.code, excinfo.value.message) == ("llm_call_failed", "第 2 个单元调用失败：连接模型服务失败：ReadTimeout")
    assert_nothing_was_written(document_id)


def test_blocks_round_trip_through_database(document_id):
    table = Block("t1", 4, 4, "table", "a | b", bbox=(1.0, 2.0, 3.0, 4.0), table={"rows": [["a", "b"]]}, page_estimated=True)
    from server.db import list_blocks
    from server.services.document_model import DocumentModel
    from server.services.documents import _store_blocks

    model = DocumentModel(filename="x", document_hash="abc", pages=[], blocks=BLOCKS + [table])
    with transaction() as conn:
        _store_blocks(conn, document_id, model)
    with connect() as conn:
        from server.db import list_blocks

        restored = blocks_from_rows(list_blocks(conn, document_id))
    assert [(block.block_id, block.kind, block.text, block.bbox, block.table, block.page_estimated) for block in restored] == [(b.block_id, b.kind, b.text, b.bbox, b.table, b.page_estimated) for b in BLOCKS + [table]]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_DIM", "256")
    monkeypatch.delenv("CYBERTRON_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("CYBERTRON_LLM_MODEL", raising=False)
    with TestClient(app) as test_client:
        yield test_client


def api_script(user: str) -> dict:
    requirements = []
    for block_id, info in unit_blocks(user).items():
        if info["text"].startswith("投标人应提供型式试验报告"):
            requirements.append(requirement(block_id, "投标人应提供型式试验报告。"))
        if info["text"].startswith("额定容量"):
            requirements.append(requirement(block_id, "额定容量：240 MVA"))
    return {"verdicts": verdicts_for(user), "requirements": requirements}


SPEC = "投标人应提供型式试验报告。卖方应提供备品备件清单。\n质保期不得低于 24 个月。\n额定容量：240 MVA\n"


def upload_with_rules(client) -> dict:
    """以规则通道上传并把任务同步跑完（工作线程数是 0）：上传请求里只入库、建任务，不做抽取。"""
    uploaded = client.post("/api/documents", files={"file": ("spec.txt", SPEC.encode("utf-8"), "text/plain")}, data={"mode": "rules"})
    assert uploaded.status_code == 201, uploaded.text
    document = uploaded.json()
    assert (document["job"]["mode"], document["job"]["status"]) == ("rules", "queued")
    jobs.run_job(document["job"]["id"])
    return document


def start_hybrid_job(client, document_id: str) -> dict:
    created = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "hybrid"})
    assert created.status_code == 201, created.text
    jobs.run_job(created.json()["id"])
    return client.get(f"/api/analysis/jobs/{created.json()['id']}").json()


def test_jobs_rerun_with_llm_and_expose_rejections(client, monkeypatch):
    document = upload_with_rules(client)
    first_run = client.get(f"/api/documents/{document['id']}/runs").json()["items"][0]
    assert first_run["mode"] == "rules" and first_run["stats"]["requirements_created"] == 3
    monkeypatch.setattr(jobs_module, "get_llm", lambda: FakeLLM(api_script))
    rerun = start_hybrid_job(client, document["id"])
    assert rerun["status"] == "needs_review" and rerun["mode"] == "hybrid"
    runs = client.get(f"/api/documents/{document['id']}/runs").json()["items"]
    assert [run["mode"] for run in runs] == ["hybrid", "rules"] and runs[0]["id"] == rerun["run_id"]
    assert runs[0]["stats"]["llm_accepted"] == 2
    assert runs[0]["stats"]["requirements_created"] == 1 and runs[0]["stats"]["duplicates_existing"] == 3
    assert rerun["result"] == {"run_id": rerun["run_id"], "requirements_created": 1, "duplicates_existing": 3, "needs_review": 0}
    suggestions = client.get(f"/api/documents/{document['id']}/suggestions").json()["items"]
    assert {item["source"] for item in suggestions} == {"llm", "rules"}
    requirement_items = client.get("/api/requirements").json()["items"]
    llm_requirement = next(item for item in requirement_items if item["source"] == "llm" and item["original_text"].startswith("额定容量"))
    detail = client.get(f"/api/requirements/{llm_requirement['id']}").json()
    assert detail["suggestion"]["model"] == "fake-model" and detail["blocks"][0]["text"].startswith("额定容量")
    verdict_items = client.get(f"/api/runs/{runs[0]['id']}").json()["verdict_items"]
    assert verdict_items and {item["verdict"] for item in verdict_items} == {"requirement"}
    assert client.post("/api/analysis/jobs", json={"document_id": "nope", "mode": "hybrid"}).status_code == 404
    assert client.get("/api/runs/nope").status_code == 404


def test_review_flag_is_cleared_by_saving_or_explicitly_and_source_filter_works(client, monkeypatch):
    document = upload_with_rules(client)
    monkeypatch.setattr(jobs_module, "get_llm", lambda: FakeLLM(api_script))
    assert start_hybrid_job(client, document["id"])["status"] == "needs_review"
    flagged = client.get("/api/requirements", params={"needs_review": "true"}).json()["items"]
    assert {item["original_text"] for item in flagged} == {"卖方应提供备品备件清单。", "质保期不得低于 24 个月。"}
    assert {item["source"] for item in client.get("/api/requirements", params={"source": "llm"}).json()["items"]} == {"llm"}
    assert client.get("/api/requirements", params={"source": "magic"}).status_code == 400
    spare, reviewed = flagged[0], flagged[1]
    assert client.patch(f"/api/requirements/{spare['id']}", json={}).status_code == 400
    cleared = client.patch(f"/api/requirements/{spare['id']}", json={"clear_review": True}).json()["requirement"]
    assert cleared["needs_review"] is False and cleared["revision"] == spare["revision"] + 1 and cleared["compliance_status"] == "unknown"
    saved = client.patch(f"/api/requirements/{reviewed['id']}", json={"compliance_status": "met", "workflow_state": "approved", "review_note": "已确认"}).json()["requirement"]
    assert saved["needs_review"] is False and saved["compliance_status"] == "met"
    assert client.get("/api/requirements", params={"needs_review": "true"}).json()["items"] == []
    audit = json.loads(client.get(f"/api/requirements/{spare['id']}").json()["audits"][0]["detail"])
    assert audit == {"cleared_review": "规则命中但 LLM 未抽取，请复核是否漏抽"}
    assert client.delete(f"/api/documents/{document['id']}").json()["deleted"] is True
    with connect() as conn:
        remaining = {table: conn.execute(f"SELECT COUNT(*) FROM {table} WHERE document_id = ?", (document["id"],)).fetchone()[0] for table in ("requirements", "document_blocks", "extraction_runs", "requirement_suggestions", "analysis_jobs")}
        remaining["block_verdicts"] = conn.execute("SELECT COUNT(*) FROM block_verdicts WHERE run_id NOT IN (SELECT id FROM extraction_runs)").fetchone()[0]
        remaining["analysis_runs"] = conn.execute("SELECT COUNT(*) FROM analysis_runs WHERE job_id NOT IN (SELECT id FROM analysis_jobs)").fetchone()[0]
    assert set(remaining.values()) == {0}  # 任务随文档删除，调用记录随任务删除


def test_jobs_are_refused_for_documents_parsed_before_blocks_existed(client, monkeypatch):
    monkeypatch.setattr(jobs_module, "get_llm", lambda: FakeLLM(api_script))
    legacy = str(uuid.uuid4())
    with transaction() as conn:
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (legacy, "legacy.txt", ".txt", 1, "legacy-hash", "ready", 1, 0, now(), "[]", "", ""),
        )
    for mode in ("rules", "hybrid"):
        response = client.post("/api/analysis/jobs", json={"document_id": legacy, "mode": mode})
        assert response.status_code == 409 and "重新上传" in response.json()["detail"]
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM analysis_jobs WHERE document_id = ?", (legacy,)).fetchone()[0] == 0  # 不产生必然失败的任务
