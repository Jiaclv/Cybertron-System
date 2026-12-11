"""重跑差异：对比同一份文档两次抽取运行各自的输出。只读，不改动任何需求。

两次运行都由 FakeLLM 经仅 LLM 模式的同步抽取产生（不读 .env、不调用模型），差异走接口取回。
最后一个用例走完整的一条链路：上传文档、规则任务、批准、仅 LLM 的任务，模型是仓库自带的假模型服务（本机回环地址）。
"""
from __future__ import annotations

import threading
import uuid
from http.server import HTTPServer

import pytest
from fastapi.testclient import TestClient

import fake_llm_server
from server import jobs
from server.db import connect, list_requirements, now, transaction
from server.main import app
from server.services import llm_extraction
from server.services.analysis_diff import DiffError, compute_diff, resolve_runs
from server.services.document_model import Block, DocumentModel, Page
from server.services.documents import _store_blocks
from server.services.extraction_runs import run_extraction
from fakes import FakeLLM, verdicts_for

PARSER = "docmodel-v1"
Q1 = "投标人应提供完整的型式试验报告。"
Q2 = "设备应在交付前完成例行试验。"
Q3 = "短路阻抗：12 %，应符合 GB 1094.1-2013 的要求。"
Q4 = "质保期应不少于 36 个月。"
Q5 = "额定容量：240 MVA。"
Q6 = "变压器应按 GB 1094.1-2013 执行。"
Q7 = "套管应便于更换。"
Q8 = "绝缘油应提供出厂试验报告。"
TEXT = {"b1": Q1, "b2": Q2, "b3": Q3, "b4": Q4, "b5": Q5, "b6": Q6, "b7": Q7, "b8": Q8}
PARAMETER = {"name": "短路阻抗", "value": "12", "unit": "%", "comparator": "=", "tolerance": None}
STANDARD = {"code": "GB 1094.1-2013"}
DIFF_NOTE = "差异只用于对比，不改动任何需求；removed 表示本次运行没有再抽出，是否驳回由人判断。"
CANDIDATE_KEYS = {"suggestion_id", "run_id", "source", "block_ids", "quote", "requirement_text", "mandatory", "modality", "category", "discipline", "risk", "risk_type", "model", "parameters", "standards"}
ITEM_KEYS = {"kind", "base", "target", "changes", "requirement", "approved_missing"}
TABLES = ("documents", "requirements", "requirements_fts", "embeddings", "audit_events", "document_blocks", "extraction_runs", "block_verdicts", "requirement_suggestions", "analysis_jobs", "analysis_runs")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "diff.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv("CYBERTRON_EMBEDDING_DIM", "256")
    monkeypatch.delenv("CYBERTRON_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("CYBERTRON_LLM_MODEL", raising=False)
    with TestClient(app) as test_client:
        yield test_client


def requirement(block: str, quote: str, text: str | None = None, **overrides) -> dict:
    """一条模型建议：块用短名（b1…），Sample.run 会换成这份文档里真实的块 ID。"""
    return {"block_ids": [block], "quote": quote, "requirement_text": text or quote, "mandatory": False, "modality": None, "category": "性能参数", "discipline": "电磁与损耗", "risk": "low", "risk_type": "无", "risk_reason": "", **overrides}


class Sample:
    """一份文档：用到的每个句子一个块（块 ID 带这份文档的前缀，多份文档互不冲突）。"""

    def __init__(self, blocks: list[str], name: str = "差异.txt") -> None:
        self.id = str(uuid.uuid4())
        self.ids = {block: f"{self.id[:8]}-{block}" for block in blocks}
        model = DocumentModel(filename=name, document_hash=self.id, pages=[Page(1)], blocks=[Block(self.ids[block], index, 3, "paragraph", TEXT[block]) for index, block in enumerate(blocks, start=1)])
        with transaction() as conn:
            conn.execute(
                "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model, parser_version, block_count, ocr_page_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.id, name, ".txt", 10, self.id, "ready", 1, 0, now(), "[]", "", "", PARSER, len(model.blocks), 0),
            )
            _store_blocks(conn, self.id, model)

    def run(self, requirements: list[dict]) -> str:
        """用仅 LLM 模式抽取一次（文档只有一个单元），返回运行 ID。"""
        real = [{**item, "block_ids": [self.ids[block] for block in item["block_ids"]]} for item in requirements]

        def script(user: str) -> dict:
            return {"verdicts": verdicts_for(user), "requirements": real}

        return run_extraction([Block(self.ids[block], index, 3, "paragraph", TEXT[block]) for index, block in enumerate(self.ids, start=1)], self.id, "llm", FakeLLM(script), PARSER)["run_id"]

    def requirement_by(self, field: str, value: str) -> dict:
        with connect() as conn:
            return next(item for item in list_requirements(conn) if item["document_id"] == self.id and item[field] == value)


def snapshot() -> dict:
    """全部业务表的每一行：用来证明差异接口是只读的。"""
    with connect() as conn:
        return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in TABLES}


def candidate(run_id: str, block_id: str, quote: str, text: str | None = None, **overrides) -> dict:
    item = {
        "suggestion_id": None, "run_id": run_id, "source": "llm", "block_ids": [block_id], "quote": quote, "requirement_text": text or quote, "mandatory": False, "modality": None,
        "category": "性能参数", "discipline": "电磁与损耗", "risk": "low", "risk_type": "无", "model": "fake-model", "parameters": [], "standards": [],
    }
    return {**item, **overrides}


def summary(item: dict) -> dict:
    """需求此刻的状态：差异条目里 requirement 的形状。"""
    return {"id": item["id"], "workflow_state": item["workflow_state"], "revision": item["revision"], "human_edited": item["human_edited"]}


def diff(client, document_id: str, **params) -> dict:
    """取回差异并核对形状。条目里的 suggestion_id 已核对过是库里真实的建议行，核对之后置空，方便与期望值整体比较。"""
    response = client.get(f"/api/documents/{document_id}/analysis-diff", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"document_id", "base_run_id", "target_run_id", "summary", "items", "note"} and body["document_id"] == document_id
    assert set(body["summary"]) == {"added", "removed", "modified", "reworded", "unchanged"} and body["note"] == DIFF_NOTE
    assert all(set(item) == ITEM_KEYS for item in body["items"])
    with connect() as conn:
        for item in body["items"]:
            for side in ("base", "target"):
                row = item[side]
                if row is None:
                    continue
                stored = conn.execute("SELECT run_id, quote, requirement_text FROM requirement_suggestions WHERE id = ?", (row["suggestion_id"],)).fetchone()
                assert stored is not None and tuple(stored) == (row["run_id"], row["quote"], row["requirement_text"])  # suggestion_id 是库里真实的建议行
                assert set(row) == CANDIDATE_KEYS
                row["suggestion_id"] = None
    return body


def test_diff_reports_each_kind_once_and_does_not_list_identical_candidates(client):
    sample = Sample(["b1", "b2", "b3", "b4", "b5"])
    base = sample.run([
        requirement("b1", Q1),  # 两次运行完全相同：计入 unchanged，不列出
        requirement("b2", Q2),  # 目标运行只换了表述：仅表述变化
        requirement("b3", Q3),  # 目标运行的标签变了：标签变化
        requirement("b4", Q4),  # 目标运行没有再抽出：移除；它的需求已被批准
    ])
    saved = client.patch(f"/api/requirements/{sample.requirement_by('original_text', Q4)['id']}", json={"compliance_status": "met", "workflow_state": "approved", "owner": "王工"})
    assert saved.status_code == 200, saved.text
    target = sample.run([
        requirement("b1", Q1),
        requirement("b2", Q2, text="设备应在交付前完成例行试验，并提交试验记录。"),
        requirement("b3", Q3, risk="medium", risk_reason="参数偏差影响验收", parameters=[PARAMETER], standards=[STANDARD]),
        requirement("b5", Q5),
    ])
    body = diff(client, sample.id)
    assert (body["base_run_id"], body["target_run_id"]) == (base, target)
    assert body["summary"] == {"added": 1, "removed": 1, "modified": 1, "reworded": 1, "unchanged": 1}
    assert [item["kind"] for item in body["items"]] == ["added", "removed", "modified", "reworded"]  # 按 added、removed、modified、reworded 分组
    added, removed, modified, reworded = body["items"]
    assert added == {
        "kind": "added", "base": None, "target": candidate(target, sample.ids["b5"], Q5), "changes": {},
        "requirement": summary(sample.requirement_by("original_text", Q5)), "approved_missing": False,
    }
    approved = sample.requirement_by("original_text", Q4)
    assert (approved["workflow_state"], approved["revision"], approved["human_edited"]) == ("approved", 2, False)
    assert removed == {
        "kind": "removed", "base": candidate(base, sample.ids["b4"], Q4), "target": None, "changes": {},
        "requirement": summary(approved), "approved_missing": True,  # 已批准需求在本次运行中未再出现
    }
    assert modified == {
        "kind": "modified", "base": candidate(base, sample.ids["b3"], Q3), "target": candidate(target, sample.ids["b3"], Q3, risk="medium", parameters=[PARAMETER], standards=[STANDARD]),
        "changes": {"risk": ["low", "medium"], "parameters": [[], [PARAMETER]], "standards": [[], [STANDARD]]},
        "requirement": summary(sample.requirement_by("original_text", Q3)), "approved_missing": False,
    }
    assert reworded == {
        "kind": "reworded", "base": candidate(base, sample.ids["b2"], Q2), "target": candidate(target, sample.ids["b2"], Q2, text="设备应在交付前完成例行试验，并提交试验记录。"), "changes": {},
        "requirement": summary(sample.requirement_by("original_text", Q2)), "approved_missing": False,
    }
    assert Q1 not in {item[side]["quote"] for item in body["items"] for side in ("base", "target") if item[side]}  # 完全相同的候选不出现在条目里


def test_candidates_sharing_a_quote_are_paired_in_order_and_rejected_ones_do_not_count(client):
    sample = Sample(["b6", "b7", "b8"])
    texts = {"试验": "变压器应按 GB 1094.1-2013 执行试验。", "检查": "变压器应按 GB 1094.1-2013 执行检查。", "安装": "变压器应按 GB 1094.1-2013 执行安装。"}
    base = sample.run([
        requirement("b6", Q6, text=texts["试验"]), requirement("b6", Q6, text=texts["检查"]),  # 同一引文拆成两条
        requirement("b7", Q7, text="套管应便于现场更换。"), requirement("b7", Q7, text="套管应便于检修时更换。"),
        requirement("b8", Q8),
    ])
    target = sample.run([
        requirement("b6", Q6, text=texts["试验"]), requirement("b6", Q6, text=texts["检查"]), requirement("b6", Q6, text=texts["安装"]),  # 多抽出的一条
        requirement("b7", Q7, text="套管应能在检修时更换。"), requirement("b7", Q7, text="套管应能在现场更换。"),  # 两条的措辞都变了：按顺序配对
        requirement("b8", Q8, parameters=[{"name": "报告份数", "value": "3", "unit": "份"}]),  # 数值和单位不在原文：被校验门拒收，不算这次运行的输出
    ])
    with connect() as conn:  # 新抽出那条关联的需求后来被删掉了：建议行的 requirement_id 被置空
        conn.execute("DELETE FROM requirements WHERE id = ?", (sample.requirement_by("normalized_text", texts["安装"])["id"],))
        conn.commit()
    body = diff(client, sample.id)
    assert body["summary"] == {"added": 1, "removed": 1, "modified": 0, "reworded": 2, "unchanged": 2}
    assert [item["kind"] for item in body["items"]] == ["added", "removed", "reworded", "reworded"]
    added, removed, *reworded = body["items"]
    # 多抽出的那一条规范化文本排在最前面：先配上文本完全相同的两条，剩下的才是新增，不会被错配成"仅表述变化"
    assert added == {"kind": "added", "base": None, "target": candidate(target, sample.ids["b6"], Q6, text=texts["安装"]), "changes": {}, "requirement": None, "approved_missing": False}
    assert removed == {"kind": "removed", "base": candidate(base, sample.ids["b8"], Q8), "target": None, "changes": {}, "requirement": summary(sample.requirement_by("original_text", Q8)), "approved_missing": False}
    assert [(item["base"]["requirement_text"], item["target"]["requirement_text"]) for item in reworded] == [
        ("套管应便于检修时更换。", "套管应能在检修时更换。"), ("套管应便于现场更换。", "套管应能在现场更换。"),
    ]
    assert all(item["changes"] == {} and item["base"]["quote"] == item["target"]["quote"] == Q7 for item in reworded)
    with connect() as conn:
        rejected = conn.execute("SELECT validation_errors FROM requirement_suggestions WHERE run_id = ? AND validation_status = 'rejected'", (target,)).fetchall()
    assert [row[0] for row in rejected] == ['["parameter_number_not_in_source: 3", "parameter_unit_not_in_source: 份"]']


def test_explicit_runs_are_honoured_errors_are_reported_and_nothing_is_written(client):
    sample = Sample(["b1", "b2"])
    first = sample.run([requirement("b1", Q1)])
    second = sample.run([requirement("b1", Q1), requirement("b2", Q2)])
    third = sample.run([requirement("b2", Q2)])
    foreign = Sample(["b1"], name="另一份.txt").run([requirement("b1", Q1)])  # 别的文档的一次运行
    url = f"/api/documents/{sample.id}/analysis-diff"
    before = snapshot()
    default = diff(client, sample.id)
    assert (default["base_run_id"], default["target_run_id"]) == (second, third) and default["summary"] == {"added": 0, "removed": 1, "modified": 0, "reworded": 0, "unchanged": 1}
    assert diff(client, sample.id, base_run_id=second, target_run_id=third) == default  # 显式给出同一对：结果相同
    assert diff(client, sample.id, target_run_id=third) == default and diff(client, sample.id, base_run_id=second) == default  # 只给一个：另一个按默认规则取
    oldest = diff(client, sample.id, base_run_id=first, target_run_id=second)  # 显式指定更早的一对
    assert (oldest["base_run_id"], oldest["target_run_id"], oldest["summary"]) == (first, second, {"added": 1, "removed": 0, "modified": 0, "reworded": 0, "unchanged": 1})
    backwards = diff(client, sample.id, base_run_id=third, target_run_id=first)  # 反过来比：新增和移除对调
    assert (backwards["base_run_id"], backwards["target_run_id"], backwards["summary"]) == (third, first, {"added": 1, "removed": 1, "modified": 0, "reworded": 0, "unchanged": 0})
    same = client.get(url, params={"base_run_id": second, "target_run_id": second})
    assert same.status_code == 422 and same.json()["detail"] == "基线运行和目标运行不能是同一个"
    assert client.get(url, params={"base_run_id": third}).json()["detail"] == "基线运行和目标运行不能是同一个"  # 目标默认是最近一次，正好也是它
    for params in ({"base_run_id": foreign}, {"target_run_id": foreign}, {"base_run_id": first, "target_run_id": str(uuid.uuid4())}):
        missing = client.get(url, params=params)
        assert missing.status_code == 404 and missing.json()["detail"] == "抽取运行不存在或不属于这份文档", params
    missing_document = client.get(f"/api/documents/{uuid.uuid4()}/analysis-diff")
    assert missing_document.status_code == 404 and missing_document.json()["detail"] == "文档不存在"
    no_earlier = client.get(url, params={"target_run_id": first})
    assert no_earlier.status_code == 409 and no_earlier.json()["detail"] == "目标运行之前没有更早的抽取运行，没有可比较的基线"
    assert snapshot() == before  # 只读：调用前后各表内容一致（审计里也没有多出任何事件）


def test_a_document_with_fewer_than_two_runs_has_no_baseline(client):
    once = Sample(["b1"])
    run_id = once.run([requirement("b1", Q1)])
    response = client.get(f"/api/documents/{once.id}/analysis-diff")
    assert response.status_code == 409 and response.json()["detail"] == "这份文档只有一次抽取运行，没有可比较的基线"
    never = Sample(["b1"])
    response = client.get(f"/api/documents/{never.id}/analysis-diff")
    assert response.status_code == 409 and response.json()["detail"] == "这份文档还没有抽取运行，没有可比较的基线"
    assert client.get(f"/api/documents/{never.id}/analysis-diff", params={"target_run_id": run_id}).status_code == 404
    with connect() as conn:
        with pytest.raises(DiffError) as excinfo:
            compute_diff(conn, once.id, run_id, run_id)
        assert (excinfo.value.status, excinfo.value.message) == (422, "基线运行和目标运行不能是同一个")
        with pytest.raises(DiffError, match="只有一次抽取运行"):
            resolve_runs(conn, once.id)
        with pytest.raises(DiffError, match="还没有抽取运行"):
            resolve_runs(conn, never.id)


def failed_run(document_id: str, block_ids) -> str:
    """照上一版程序 _record_failed 的写法：失败的抽取也写一行运行记录（状态 failed，带着错误和块判定），没有任何建议行。"""
    run_id = str(uuid.uuid4())
    with transaction() as conn:
        conn.execute(
            "INSERT INTO extraction_runs(id, document_id, mode, status, llm_configured, model, prompt_version, parser_version, taxonomy_version, stats_json, error, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, document_id, "hybrid", "failed", 1, "fake-model", "extract-v1", PARSER, "rules-v2", "{}", "第 1 个单元调用失败：模型服务返回 503", now()),
        )
        conn.executemany("INSERT INTO block_verdicts(run_id, block_id, verdict) VALUES(?,?,?)", [(run_id, block_id, "missing") for block_id in block_ids])
    return run_id


def test_only_completed_runs_are_compared_so_a_legacy_failed_run_is_neither_baseline_nor_target(client):
    """旧版本会给失败的抽取也写一行运行记录。它没有可比的输出，不算一次运行，也不当目标：否则基线的全部输出都会被算成"移除"，
    已批准的还会带上"已批准需求在本次运行中未再出现"。显式指定它时给 409。"""
    sample = Sample(["b1", "b2"])
    first = sample.run([requirement("b1", Q1), requirement("b2", Q2)])
    approved = client.patch(f"/api/requirements/{sample.requirement_by('original_text', Q2)['id']}", json={"compliance_status": "met", "workflow_state": "approved"})
    assert approved.status_code == 200, approved.text
    failed = failed_run(sample.id, sample.ids.values())
    url = f"/api/documents/{sample.id}/analysis-diff"
    unfinished = "抽取运行没有完成，没有可比较的输出"
    single = client.get(url)
    assert single.status_code == 409 and single.json()["detail"] == "这份文档只有一次抽取运行，没有可比较的基线"  # 失败的那次不算
    for params in ({"base_run_id": failed}, {"target_run_id": failed}, {"base_run_id": failed, "target_run_id": first}):
        response = client.get(url, params=params)
        assert response.status_code == 409 and response.json()["detail"] == unfinished, params
    assert client.get(f"/api/runs/{failed}").status_code == 200  # 运行记录本身还在，只是不参与差异
    only_failed = Sample(["b1"], name="只有失败记录.txt")
    only_failed_run = failed_run(only_failed.id, only_failed.ids.values())
    never = client.get(f"/api/documents/{only_failed.id}/analysis-diff")
    assert never.status_code == 409 and never.json()["detail"] == "这份文档还没有抽取运行，没有可比较的基线"
    assert client.get(f"/api/documents/{only_failed.id}/analysis-diff", params={"target_run_id": only_failed_run}).status_code == 409
    assert client.get(f"/api/documents/{only_failed.id}/analysis-diff", params={"target_run_id": failed}).status_code == 404  # 别的文档的运行
    second = sample.run([requirement("b1", Q1), requirement("b2", Q2)])
    body = diff(client, sample.id)
    assert (body["base_run_id"], body["target_run_id"]) == (first, second)  # 比较的是最近两次完成的运行，中间失败的那次被跳过
    assert body["summary"] == {"added": 0, "removed": 0, "modified": 0, "reworded": 0, "unchanged": 2} and body["items"] == []  # 已批准的那条没有被算成"移除"
    missing = client.get(url, params={"base_run_id": str(uuid.uuid4())})
    assert missing.status_code == 404 and missing.json()["detail"] == "抽取运行不存在或不属于这份文档"  # 不存在的运行仍然是 404


# ---------- 界面验收用的那段样例：规则任务为基线，仅 LLM 的任务为目标 ----------

# 与 scripts/verify-ui.mjs 的重跑差异一段是同一段文字：带"（伪造标准）"的那一行不含规则触发词，规则通道抽不到它。
DIFF_SAMPLE = [
    "差异验收文档，以下每一行是一条独立的技术要求。",
    "变压器应按国家标准完成例行试验，并提供完整的试验报告。",
    "设备应在交付前完成例行试验（改述标记）。",
    "短路阻抗：12 %，应符合 GB 1094.1-2013 的要求。",
    "质保期应不少于 36 个月。",
    "额定容量：240 MVA（不确定标记）。",
    "额定电流：1250 A（伪造参数）。",
    "认证依据：按国家标准执行（伪造标准）。",
]
RULES_TEXTS = sorted([
    "变压器应按国家标准完成例行试验，并提供完整的试验报告。", "设备应在交付前完成例行试验（改述标记）。", "短路阻抗：12 %，应符合 GB 1094.1-2013 的要求。", "质保期应不少于 36 个月。",
])


@pytest.fixture()
def fake_llm_service(monkeypatch):
    """仓库自带的假模型服务，跑在本机回环地址的临时端口上：任务经真实的 HTTP 适配器调用它，不读 .env，请求不出本机。"""
    monkeypatch.setattr(fake_llm_server.Handler, "log_message", lambda *args, **kwargs: None)
    server = HTTPServer(("127.0.0.1", 0), fake_llm_server.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


def counts(job: dict) -> dict:
    """任务结果里的三个计数。"""
    return {key: value for key, value in job["result"].items() if key != "run_id"}


def run_to_the_end(client, job_id: str) -> dict:
    assert jobs.run_job(job_id) is True
    job = client.get(f"/api/analysis/jobs/{job_id}").json()
    assert job["status"] == "needs_review", job
    return job


def test_rules_job_then_llm_job_on_the_acceptance_sample_yields_one_entry_of_each_kind(client, monkeypatch, fake_llm_service):
    """上传那段样例，规则任务先分析（基线），批准其中一条，再建仅 LLM 的任务（目标），然后对比最近两次分析；最后用规则通道再分析一次。

    假模型漏抽已批准的那条（移除）、改述一条（仅表述变化）、给一条多出参数和标准号并改了风险（标签变化）、新抽出一条标注不确定的（新增，带需复核标记）；
    它伪造的参数单位和标准号都被校验门拦下，不算这次运行的输出。
    """
    for key, value in {"CYBERTRON_LLM_BASE_URL": fake_llm_service, "CYBERTRON_LLM_MODEL": "fake-chat"}.items():
        monkeypatch.setenv(key, value)
    uploaded = client.post("/api/documents", files={"file": ("差异.txt", "\n".join(DIFF_SAMPLE).encode("utf-8"), "text/plain")}, data={"mode": "rules"})
    assert uploaded.status_code == 201, uploaded.text
    document_id, rules_job = uploaded.json()["id"], uploaded.json()["job"]
    assert (rules_job["mode"], rules_job["units_total"]) == ("rules", 0)
    assert counts(run_to_the_end(client, rules_job["id"])) == {"requirements_created": 4, "duplicates_existing": 0, "needs_review": 0}
    before = client.get(f"/api/documents/{document_id}").json()["requirements"]
    assert sorted(item["normalized_text"] for item in before) == RULES_TEXTS
    assert all((item["parameters"], item["standards"], item["uncertainty_reason"], item["human_edited"]) == ([], [], None, False) for item in before)  # 规则候选没有结构化字段
    warranty = next(item for item in before if item["normalized_text"] == "质保期应不少于 36 个月。")
    approved = client.patch(f"/api/requirements/{warranty['id']}", json={"compliance_status": "met", "workflow_state": "approved"})
    assert approved.status_code == 200, approved.text
    created = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "llm"})
    assert created.status_code == 201, created.text
    llm_job = run_to_the_end(client, created.json()["id"])
    assert (llm_job["model"], llm_job["prompt_version"]) == ("fake-chat", llm_extraction.PROMPT_VERSION)
    assert counts(llm_job) == {"requirements_created": 1, "duplicates_existing": 3, "needs_review": 1}
    document = client.get(f"/api/documents/{document_id}").json()
    assert [run["mode"] for run in document["runs"]] == ["llm", "rules"]  # 新的在前
    stats = document["runs"][0]["stats"]
    assert (stats["llm_accepted"], stats["llm_rejected"]) == (4, 2)  # 通过 4 条；伪造的参数单位和伪造的标准号各被拦下一条
    assert sorted(stats["rejected_by_reason"].items()) == [("parameter_unit_not_in_source", 1), ("standard_not_in_source", 1)]
    body = diff(client, document_id)
    assert (body["base_run_id"], body["target_run_id"]) == (document["runs"][1]["id"], document["runs"][0]["id"])  # 默认：基线是目标之前最近的一次
    assert body["summary"] == {"added": 1, "removed": 1, "modified": 1, "reworded": 1, "unchanged": 1}
    assert [item["kind"] for item in body["items"]] == ["added", "removed", "modified", "reworded"]
    assert [item["approved_missing"] for item in body["items"]] == [False, True, False, False]
    added, removed, modified, reworded = body["items"]
    listed = client.get("/api/requirements").json()["items"]
    uncertain = next(item for item in listed if item["normalized_text"] == "额定容量：240 MVA（不确定标记）。")
    # 新增：假模型标注不确定的那条。它挂的需求带需复核标记，结构化参数原样存取（tolerance 没有时是 null，不是缺键）。
    assert (added["base"], added["target"]["run_id"], added["target"]["requirement_text"], added["target"]["quote"]) == (None, document["runs"][0]["id"], uncertain["normalized_text"], uncertain["original_text"])
    assert (uncertain["source"], uncertain["model"], uncertain["uncertainty_reason"], uncertain["human_edited"], uncertain["revision"]) == ("llm", "fake-chat", "原文只有参数值，没有明确的义务表述", False, 1)
    assert (uncertain["needs_review"], uncertain["review_reason"]) == (True, "模型标注不确定：原文只有参数值，没有明确的义务表述")
    assert uncertain["parameters"] == [{"name": "额定容量", "value": "240", "unit": "MVA", "comparator": "=", "tolerance": None}] and uncertain["standards"] == []
    assert (added["requirement"]["id"], added["requirement"]["workflow_state"]) == (uncertain["id"], "pending")
    # 移除：假模型故意漏抽的那条。它的需求已被批准，重跑没有动它。
    assert (removed["base"]["requirement_text"], removed["base"]["source"], removed["target"]) == ("质保期应不少于 36 个月。", "rules", None)
    assert removed["requirement"] == {"id": warranty["id"], "workflow_state": "approved", "revision": 2, "human_edited": False} and removed["approved_missing"] is True
    assert next(item for item in listed if item["id"] == warranty["id"])["workflow_state"] == "approved"
    # 标签变化：同一句话，模型多给出了参数和标准号，风险等级也和规则通道不同。changes 逐项给出"旧 → 新"，界面据此写出"风险等级：一般 → 需关注"和各项数量。
    impedance = next(item for item in listed if item["normalized_text"].startswith("短路阻抗"))
    assert (modified["base"]["requirement_text"], modified["target"]["requirement_text"]) == ("短路阻抗：12 %，应符合 GB 1094.1-2013 的要求。",) * 2
    assert modified["changes"] == {"risk": ["low", "medium"], "parameters": [[], [PARAMETER]], "standards": [[], [STANDARD]]}
    assert modified["requirement"] == {"id": impedance["id"], "workflow_state": "pending", "revision": 1, "human_edited": False}
    # 与已有需求重复的那条：需求本身还是规则通道当时抽出的样子，重跑没有拿模型给的参数、标准号去覆盖它（要看这次的产出，看差异条目）。
    assert (impedance["source"], impedance["parameters"], impedance["standards"]) == ("rules", [], [])
    # 仅表述变化：引文相同，模型给出的表述去掉了标记；标签没有变，所以 changes 为空。
    assert (reworded["base"]["requirement_text"], reworded["target"]["requirement_text"], reworded["base"]["quote"] == reworded["target"]["quote"], reworded["changes"]) == (
        "设备应在交付前完成例行试验（改述标记）。", "设备应在交付前完成例行试验。", True, {},
    )
    # 规则通道再分析一次：四条规则候选都已存在，只是重复、不新增，已批准的那条和它挂的需求不受影响。
    # 新的最近两次是 LLM 运行 → 规则重跑：已批准的那一句又抽到了，不再提示"未再出现"；方向反过来，新增和移除也对调。
    rerun = client.post("/api/analysis/jobs", json={"document_id": document_id, "mode": "rules"})
    assert rerun.status_code == 201, rerun.text
    rerun_job = run_to_the_end(client, rerun.json()["id"])
    assert counts(rerun_job) == {"requirements_created": 0, "duplicates_existing": 4, "needs_review": 0}
    assert rerun_job["model"] is None and rerun_job["prompt_version"] is None  # 规则任务：没有模型参与
    again = diff(client, document_id)
    assert (again["base_run_id"], again["target_run_id"]) == (document["runs"][0]["id"], rerun_job["run_id"])
    assert again["summary"] == {"added": 1, "removed": 1, "modified": 1, "reworded": 1, "unchanged": 1}
    assert [item["kind"] for item in again["items"]] == ["added", "removed", "modified", "reworded"] and [item["approved_missing"] for item in again["items"]] == [False, False, False, False]
    added_again, removed_again, modified_again, reworded_again = again["items"]
    assert (added_again["target"]["source"], added_again["target"]["requirement_text"], added_again["requirement"]["id"], added_again["requirement"]["workflow_state"]) == ("rules", "质保期应不少于 36 个月。", warranty["id"], "approved")
    assert (removed_again["base"]["source"], removed_again["base"]["requirement_text"], removed_again["requirement"]["id"]) == ("llm", "额定容量：240 MVA（不确定标记）。", uncertain["id"])
    assert (modified_again["base"]["risk"], modified_again["target"]["risk"], modified_again["changes"]) == ("medium", "low", {"risk": ["medium", "low"], "parameters": [[PARAMETER], []], "standards": [[STANDARD], []]})
    assert (reworded_again["base"]["requirement_text"], reworded_again["target"]["requirement_text"]) == ("设备应在交付前完成例行试验。", "设备应在交付前完成例行试验（改述标记）。")
    assert (diff(client, document_id, base_run_id=document["runs"][1]["id"], target_run_id=document["runs"][0]["id"])["summary"]) == body["summary"]  # 显式指定早先那一对：结果不变
    document_after = client.get(f"/api/documents/{document_id}").json()
    assert [(run["mode"], run["status"]) for run in document_after["runs"]] == [("rules", "completed"), ("llm", "completed"), ("rules", "completed")]
    warranty_now = client.get(f"/api/requirements/{warranty['id']}").json()
    assert (warranty_now["requirement"]["workflow_state"], warranty_now["requirement"]["human_edited"], warranty_now["requirement"]["revision"]) == ("approved", False, 2)  # 规则重跑没有动它
    assert (warranty_now["suggestion"]["run_id"], warranty_now["suggestion"]["decision"], warranty_now["suggestion"]["decided_at"]) == (rerun_job["run_id"], "accepted", None)  # 重跑新建的建议行继承"接受"
    assert len(client.get(f"/api/documents/{document_id}").json()["requirements"]) == 5  # 规则 4 条加模型新增的 1 条，规则重跑没有多出需求
