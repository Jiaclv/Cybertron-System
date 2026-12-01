from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient

import server.main as main_module
from server.db import connect, get_run, get_requirement, init_database, list_requirements, list_runs, list_suggestions, now, transaction
from server.llm.base import LLMError
from server.services.document_model import Block
from server.services.extraction_runs import blocks_from_rows, run_extraction
from fakes import FakeLLM, requirement, unit_blocks, verdicts_for

PARSER = "docmodel-v1"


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
    assert len(llm_items) == 2 and all(item["model"] == "fake-model" and item["prompt_version"] == "extract-v1" for item in llm_items)


def test_llm_mode_only_counts_uncovered_rule_hits(document_id):
    run = run_extraction(BLOCKS, document_id, "llm", FakeLLM(SCRIPT), PARSER)
    stats = run["stats"]
    assert stats["requirements_created"] == 2 and stats["needs_review"] == 0 and stats["rule_hits_ignored"] == 2
    assert stats["rule_hits_uncovered_blocks"] == ["p2"]
    with connect() as conn:
        assert all(item["source"] == "llm" for item in list_requirements(conn))


def test_rerun_never_touches_human_review_and_links_duplicates(document_id):
    first = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(SCRIPT), PARSER)
    with connect() as conn:
        llm_requirement = next(item for item in list_requirements(conn) if item["source"] == "llm")
    with transaction() as conn:
        conn.execute("UPDATE requirements SET compliance_status = 'met', workflow_state = 'approved', revision = 5, review_note = 'ok' WHERE id = ?", (llm_requirement["id"],))
    second = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(SCRIPT), PARSER)
    assert second["run_id"] != first["run_id"]
    assert second["stats"]["requirements_created"] == 0
    assert second["stats"]["duplicates_existing"] == first["stats"]["requirements_created"]
    with connect() as conn:
        row = get_requirement(conn, llm_requirement["id"])
        assert (row["compliance_status"], row["workflow_state"], row["revision"], row["review_note"]) == ("met", "approved", 5, "ok")
        assert len(list_requirements(conn)) == first["stats"]["requirements_created"]
        assert [item["mode"] for item in list_runs(conn, document_id)] == ["hybrid", "hybrid"]
        linked = [item for item in list_suggestions(conn, document_id) if item["run_id"] == second["run_id"]]
        assert len(linked) == second["stats"]["duplicates_existing"] and all(item["requirement_id"] for item in linked)
        actions = [row["action"] for row in conn.execute("SELECT action FROM audit_events WHERE action = 'extraction_run'")]
        assert len(actions) == 2
        document = conn.execute("SELECT requirement_count, last_run_id FROM documents WHERE id = ?", (document_id,)).fetchone()
    assert document["requirement_count"] == first["stats"]["requirements_created"] and document["last_run_id"] == second["run_id"]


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


def test_safety_net_block_verdict_and_unit_cap_are_recorded(document_id, monkeypatch):
    def script(user: str) -> dict:
        verdicts = [{"block_id": block_id, "verdict": "not_requirement" if block_id == "p2" else "requirement"} for block_id in unit_blocks(user)]
        return {"verdicts": verdicts, "requirements": [requirement("p1", "投标人应提供型式试验报告。"), requirement("p3", "额定容量：240 MVA")]}

    run = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(script), PARSER)
    with connect() as conn:
        verdicts = {row["block_id"]: row["verdict"] for row in conn.execute("SELECT block_id, verdict FROM block_verdicts WHERE run_id = ?", (run["run_id"],))}
    assert verdicts == {"p1": "requirement", "p2": "rule_hit_uncovered", "p3": "requirement"}
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "40")
    monkeypatch.setenv("CYBERTRON_LLM_MAX_UNITS", "1")
    capped = run_extraction(BLOCKS, document_id, "llm", FakeLLM(script), PARSER)
    assert capped["status"] == "completed" and capped["stats"]["units"] == 3 and capped["stats"]["units_skipped"] == 2
    assert capped["stats"]["verdicts"]["not_processed"] == 2 and any("单元上限" in warning for warning in capped["stats"]["warnings"])


def test_rejections_are_persisted_with_reasons(document_id):
    script = lambda user: {"verdicts": verdicts_for(user), "requirements": [requirement("p1", "投标人应提供例行试验报告。", mandatory=True, modality="应")]}  # noqa: E731
    run = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(script), PARSER)
    assert run["stats"]["llm_rejected"] == 1 and run["stats"]["rejected_by_reason"] == {"quote_not_in_source": 1}
    with connect() as conn:
        rejected = list_suggestions(conn, document_id, "rejected")
    assert len(rejected) == 1 and rejected[0]["validation_errors"] == ["quote_not_in_source"] and rejected[0]["requirement_id"] is None
    with connect() as conn:
        assert all("例行试验报告" not in item["original_text"] for item in list_requirements(conn))


def test_llm_mode_without_llm_falls_back_to_rules_with_warning(document_id):
    run = run_extraction(BLOCKS, document_id, "llm", None, PARSER)
    assert run["mode"] == "rules" and "LLM 未配置" in run["stats"]["warnings"][0] and run["requirements_created"] == 3


def test_total_llm_failure_is_recorded_in_llm_mode_and_degrades_in_hybrid(document_id):
    failed = run_extraction(BLOCKS, document_id, "llm", FakeLLM(FAILING), PARSER)
    assert failed["status"] == "failed" and "模型服务返回 503" in failed["error"]
    with connect() as conn:
        assert list_requirements(conn) == []
        assert get_run(conn, failed["run_id"])["status"] == "failed"
        verdicts = {row["verdict"] for row in conn.execute("SELECT verdict FROM block_verdicts WHERE run_id = ?", (failed["run_id"],))}
    assert verdicts == {"missing"}
    hybrid = run_extraction(BLOCKS, document_id, "hybrid", FakeLLM(FAILING), PARSER)
    assert hybrid["mode"] == "rules" and hybrid["requirements_created"] == 3
    assert any("退回规则通道" in warning for warning in hybrid["stats"]["warnings"])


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
    with TestClient(main_module.app) as test_client:
        yield test_client


def api_script(user: str) -> dict:
    requirements = []
    for block_id, info in unit_blocks(user).items():
        if info["text"].startswith("投标人应提供型式试验报告"):
            requirements.append(requirement(block_id, "投标人应提供型式试验报告。"))
        if info["text"].startswith("额定容量"):
            requirements.append(requirement(block_id, "额定容量：240 MVA"))
    return {"verdicts": verdicts_for(user), "requirements": requirements}


def test_extract_endpoint_reruns_with_llm_and_exposes_rejections(client, monkeypatch):
    document = client.post("/api/documents", files={"file": ("spec.txt", "投标人应提供型式试验报告。卖方应提供备品备件清单。\n质保期不得低于 24 个月。\n额定容量：240 MVA\n".encode("utf-8"), "text/plain")}).json()
    assert document["run"]["mode"] == "rules" and document["requirement_count"] == 3
    monkeypatch.setattr(main_module, "get_llm", lambda: FakeLLM(api_script))
    rerun = client.post(f"/api/documents/{document['id']}/extract", json={"mode": "hybrid"})
    assert rerun.status_code == 200, rerun.text
    assert rerun.json()["mode"] == "hybrid" and rerun.json()["stats"]["llm_accepted"] == 2
    assert rerun.json()["stats"]["requirements_created"] == 1 and rerun.json()["stats"]["duplicates_existing"] == 3
    runs = client.get(f"/api/documents/{document['id']}/runs").json()["items"]
    assert [run["mode"] for run in runs] == ["hybrid", "rules"]
    suggestions = client.get(f"/api/documents/{document['id']}/suggestions").json()["items"]
    assert {item["source"] for item in suggestions} == {"llm", "rules"}
    requirement_items = client.get("/api/requirements").json()["items"]
    llm_requirement = next(item for item in requirement_items if item["source"] == "llm" and item["original_text"].startswith("额定容量"))
    detail = client.get(f"/api/requirements/{llm_requirement['id']}").json()
    assert detail["suggestion"]["model"] == "fake-model" and detail["blocks"][0]["text"].startswith("额定容量")
    verdict_items = client.get(f"/api/runs/{runs[0]['id']}").json()["verdict_items"]
    assert verdict_items and {item["verdict"] for item in verdict_items} == {"requirement"}
    assert client.post("/api/documents/nope/extract", json={"mode": "hybrid"}).status_code == 404
    assert client.get("/api/runs/nope").status_code == 404


def test_review_flag_is_cleared_by_saving_or_explicitly_and_source_filter_works(client, monkeypatch):
    document = client.post("/api/documents", files={"file": ("spec.txt", "投标人应提供型式试验报告。卖方应提供备品备件清单。\n质保期不得低于 24 个月。\n额定容量：240 MVA\n".encode("utf-8"), "text/plain")}).json()
    monkeypatch.setattr(main_module, "get_llm", lambda: FakeLLM(api_script))
    client.post(f"/api/documents/{document['id']}/extract", json={"mode": "hybrid"})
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
        remaining = {table: conn.execute(f"SELECT COUNT(*) FROM {table} WHERE document_id = ?", (document["id"],)).fetchone()[0] for table in ("requirements", "document_blocks", "extraction_runs", "requirement_suggestions")}
        remaining["block_verdicts"] = conn.execute("SELECT COUNT(*) FROM block_verdicts WHERE run_id NOT IN (SELECT id FROM extraction_runs)").fetchone()[0]
    assert set(remaining.values()) == {0}


def test_extract_endpoint_refuses_documents_parsed_before_blocks_existed(client, monkeypatch):
    monkeypatch.setattr(main_module, "get_llm", lambda: None)
    legacy = str(uuid.uuid4())
    with transaction() as conn:
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (legacy, "legacy.txt", ".txt", 1, "legacy-hash", "ready", 1, 0, now(), "[]", "", ""),
        )
    response = client.post(f"/api/documents/{legacy}/extract", json={"mode": "rules"})
    assert response.status_code == 409 and "重新上传" in response.json()["detail"]
