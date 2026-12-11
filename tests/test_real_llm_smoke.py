"""真实模型冒烟脚本的输出契约：用替换的 httpx.post 和本机回环上的假模型服务验证，不调用任何真实模型。"""
from __future__ import annotations

import importlib.util
import json as jsonlib
import sqlite3
import threading
from datetime import date, timedelta
from http.server import HTTPServer
from pathlib import Path

import httpx
import pytest
from fake_llm_server import Handler, fake_extraction
from fakes import evidence_blocks, fake_compliance, fake_rerank

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "real_llm_smoke.py"
KEY = "api-probe-secret"
THINKING = "（思考内容）不得出现在脚本的任何输出里"
CONFIG = {"CYBERTRON_LLM_BASE_URL": "https://llm.example.invalid/v1", "CYBERTRON_LLM_MODEL": "probe-chat", "CYBERTRON_LLM_API_KEY": KEY}
FABRICATED = {"verdicts": [], "requirements": [{"block_ids": ["made-up"], "quote": "伪造的引文", "requirement_text": "伪造的需求", "mandatory": False, "modality": None, "category": "性能参数", "discipline": "电磁与损耗", "risk": "low", "risk_type": "无", "risk_reason": "", "confidence": 0.9}]}


class FakeResponse:
    def __init__(self, status: int, payload: dict):
        self.status_code, self._payload = status, payload

    def json(self) -> dict:
        return self._payload


def _reply(content: str, **message_extra) -> FakeResponse:
    message = {"role": "assistant", "content": content, "reasoning_content": THINKING, **message_extra}
    return FakeResponse(200, {"choices": [{"message": message, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1500, "completion_tokens": 24000}})


def _answer(user_message: str) -> str:
    return jsonlib.dumps(fake_extraction(user_message), ensure_ascii=False)


def _compliance_answer(user_message: str) -> str:
    """符合性链路上的规矩回答：重排请求与建议请求都按正式提示词的格式，用 tests/fakes.py 的假模型作答。"""
    return jsonlib.dumps(fake_rerank(user_message) if user_message.startswith("【任务】证据重排") else fake_compliance(user_message), ensure_ascii=False)


@pytest.fixture(scope="module")
def smoke():
    spec = importlib.util.spec_from_file_location("real_llm_smoke", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def configured(monkeypatch):
    for key, value in CONFIG.items():
        monkeypatch.setenv(key, value)


@pytest.fixture()
def fake_llm_service(monkeypatch):
    """仓库自带的假模型服务，跑在本机回环地址的临时端口上；它的访问日志默认写 stdout，这里静音，免得混进被测脚本的输出。"""
    monkeypatch.setattr(Handler, "log_message", lambda *args, **kwargs: None)
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


def _run(smoke, capsys, *arguments):
    code = smoke.main(list(arguments))  # 不带参数就是原来的抽取模式；带了 --compliance 走符合性链路
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 1 and lines[0].isascii()  # stdout 只有最后一行，且是纯 ASCII 的 JSON
    report = jsonlib.loads(lines[0])
    assert tuple(report) == (smoke.COMPLIANCE_REPORT_KEYS if "--compliance" in arguments else smoke.REPORT_KEYS)
    return code, report, captured


def test_unconfigured_model_fails_clearly_without_any_request(smoke, capsys, monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: pytest.fail("未配置时不应该发出请求"))
    code, report, captured = _run(smoke, capsys)
    assert code == 2 and report == {"model": None, "reasoning_effort": None, "units": 0, "calls": 0, "elapsed_ms": 0, "prompt_tokens": 0, "completion_tokens": 0, "accepted": 0, "rejected_by_reason": {}, "warnings": []}
    assert "失败：LLM 不可用：未配置" in captured.err


def test_report_counts_every_request_and_hides_key_and_thinking(smoke, capsys, configured, monkeypatch):
    sent = []

    def fake_post(url, headers, json, timeout):
        sent.append(json)
        assert headers["Authorization"] == f"Bearer {KEY}"
        return _reply(_answer(json["messages"][-1]["content"]))

    monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", "high")
    monkeypatch.setattr(httpx, "post", fake_post)
    code, report, captured = _run(smoke, capsys)
    assert code == 0 and len(sent) == 1 and sent[0]["reasoning_effort"] == "high"
    assert (report["model"], report["reasoning_effort"], report["units"], report["calls"], report["prompt_tokens"], report["completion_tokens"]) == ("probe-chat", "high", 1, 1, 1500, 24000)
    assert report["accepted"] > 0 and report["rejected_by_reason"] == {"quote_not_in_source": 1}
    assert report["elapsed_ms"] >= 0 and report["warnings"] == []
    assert "通过：" in captured.err and "失败：" not in captured.err
    assert KEY not in captured.out + captured.err and THINKING not in captured.out + captured.err


def test_format_repair_counts_as_a_real_call(smoke, capsys, configured, monkeypatch):
    sent = []

    def fake_post(url, headers, json, timeout):
        sent.append(json)
        return _reply("这不是 JSON" if len(sent) == 1 else _answer(json["messages"][1]["content"]))

    monkeypatch.setattr(httpx, "post", fake_post)
    code, report, captured = _run(smoke, capsys)
    assert code == 0 and report["calls"] == len(sent) == 2
    assert report["warnings"] == ["共发出 2 次请求，其中 1 次是重试或格式修正"]
    assert sent[1]["messages"][-2] == {"role": "assistant", "content": "这不是 JSON"}
    assert KEY not in captured.out + captured.err and THINKING not in captured.out + captured.err


@pytest.mark.parametrize(
    ("reply", "cause", "usage"),
    [
        (lambda: (_ for _ in ()).throw(httpx.ReadTimeout("timed out")), "连接模型服务失败：ReadTimeout", (0, 0)),
        (lambda: FakeResponse(503, {}), "模型服务返回 503", (0, 0)),
        (lambda: _reply("这不是 JSON"), "模型输出无法解析为约定结构", (3000, 48000)),
    ],
    ids=["timeout", "server-error", "invalid-json"],
)
def test_call_budget_is_a_hard_limit_and_reports_the_real_cause(smoke, capsys, configured, monkeypatch, reply, cause, usage):
    """预算用尽而停下时，失败原因里既有"达到上限"，也有此前真正的失败原因；服务端已经报告过的用量也不丢。"""
    sent = []
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setattr(httpx, "post", lambda url, headers, json, timeout: (sent.append(json), reply())[1])
    code, report, captured = _run(smoke, capsys)
    assert code == 1 and len(sent) == smoke.MAX_CALLS == 2  # 重试被预算拦下，没有再发出去
    assert (report["calls"], report["accepted"], report["units"]) == (2, 0, 1)
    assert (report["prompt_tokens"], report["completion_tokens"]) == usage
    assert report["warnings"] == ["共发出 2 次请求，其中 2 次是重试或格式修正"]
    assert "失败：单元 0 调用失败：已达到调用上限（2 次请求），未发送请求；此前：" in captured.err and cause in captured.err


def test_misconfigured_model_is_reported_every_time_and_the_report_is_still_printed(smoke, capsys, configured, monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: pytest.fail("配置有误时不应该发出请求"))
    monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", "ultra")
    for _ in range(2):  # 配置写错不是"未配置"，第二次运行报的仍是真正的原因
        code, report, captured = _run(smoke, capsys)
        assert code == 2 and report == smoke.empty_report()
        assert "失败：LLM 不可用：CYBERTRON_LLM_REASONING_EFFORT 取值无效：ultra" in captured.err and "未配置" not in captured.err
    monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", "high")
    monkeypatch.setenv("CYBERTRON_LLM_TIMEOUT", "600s")  # 数值写错同样是一行 JSON 加明确的原因，而不是一段 traceback
    code, report, captured = _run(smoke, capsys)
    assert code == 2 and report == smoke.empty_report()
    assert "失败：LLM 不可用：CYBERTRON_LLM_TIMEOUT 取值无效：600s" in captured.err


def test_unexpected_failure_before_the_run_still_leaves_one_json_line_and_hides_the_key(smoke, capsys, configured, monkeypatch):
    def explode():
        raise RuntimeError(f"configuration could not be read ({KEY})")

    monkeypatch.setattr(smoke, "llm_status", explode)
    code, report, captured = _run(smoke, capsys)
    assert code == 2 and report == smoke.empty_report()
    assert "失败：脚本未能开始：RuntimeError: configuration could not be read (***)" in captured.err
    assert KEY not in captured.out + captured.err


def test_rejected_suggestions_alone_are_a_failure(smoke, capsys, configured, monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda url, headers, json, timeout: _reply(jsonlib.dumps(FABRICATED)))
    code, report, captured = _run(smoke, capsys)
    assert code == 1 and report["accepted"] == 0 and report["rejected_by_reason"] == {"unknown_block_id": 1}
    assert "失败：没有任何一条建议通过校验门" in captured.err and "拒收" in captured.err


def test_key_echoed_by_the_service_never_reaches_the_output(smoke, capsys, configured, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: FakeResponse(401, {"error": {"message": f"bad key {KEY}"}}))
    code, report, captured = _run(smoke, capsys)
    assert code == 1 and report["calls"] == 1
    assert KEY not in captured.out + captured.err and "bad key ***" in captured.err


def test_units_beyond_the_budget_are_reported_as_skipped(smoke, capsys, configured, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_UNIT_CHARS", "300")
    sent = []
    monkeypatch.setattr(httpx, "post", lambda url, headers, json, timeout: (sent.append(json), _reply(_answer(json["messages"][-1]["content"])))[1])
    code, report, captured = _run(smoke, capsys)
    assert code == 0 and len(sent) == 2 and report["calls"] == 2 and report["units"] > 2
    assert report["warnings"] == [f"{report['units'] - 2} 个单元排在 2 次调用上限之后，未调用模型：单元 {', '.join(str(index) for index in range(2, report['units']))}"]


def test_messages_carry_the_sample_file_name_and_structured_fields_are_summarised(smoke, capsys, configured, monkeypatch):
    """发给模型的消息带着样例的文件名；通过的建议里带参数、带标准引用、标注不确定的条数另起一行写在 stderr，不算失败。"""
    from server.services.sample_data import SAMPLE_DOCUMENTS

    sent = []

    def fake_post(url, headers, json, timeout):
        sent.append(json["messages"][-1]["content"])
        return _reply(_answer(json["messages"][-1]["content"]))

    monkeypatch.setattr(httpx, "post", fake_post)
    code, report, captured = _run(smoke, capsys)
    assert code == 0 and len(sent) == 1
    assert sent[0].startswith(f"【文档】{SAMPLE_DOCUMENTS[0][0]}\n【标题上下文】")  # 第一行是文档标识：样例的文件名
    lines = captured.err.splitlines()
    structured, = [line for line in lines if line.startswith("结构化字段：")]
    assert structured == "结构化字段：3 条带参数 · 3 条带标准引用 · 0 条标注不确定（已打需复核）"
    rejected_at = next(index for index, line in enumerate(lines) if line.startswith("  拒收 ·"))  # 各行"拒收"之后
    assert rejected_at < lines.index(structured) < next(index for index, line in enumerate(lines) if line.startswith("通过："))
    assert "失败：" not in captured.err


def test_real_http_round_trip_against_the_loopback_fake_service(smoke, capsys, monkeypatch, fake_llm_service):
    """不替换 httpx：请求真的发出去，但只到本机回环地址上的假模型服务。"""
    monkeypatch.setenv("CYBERTRON_LLM_BASE_URL", fake_llm_service)
    monkeypatch.setenv("CYBERTRON_LLM_MODEL", "fake-chat")
    code, report, captured = _run(smoke, capsys)
    assert code == 0
    assert (report["model"], report["reasoning_effort"], report["units"], report["calls"], report["accepted"]) == ("fake-chat", "max", 1, 1, 21)
    assert report["rejected_by_reason"] == {"quote_not_in_source": 1}
    assert report["prompt_tokens"] > 0 and report["completion_tokens"] > 0
    assert "真实调用：最多 2 次请求，发往 http://127.0.0.1:" in captured.err


# ---------- --compliance：符合性建议链路 ----------

EXPIRED = f"证据已失效（有效期至 {(date.today() - timedelta(days=1)).isoformat()}），不能作为依据"


def test_the_flag_selects_the_mode_and_nothing_else_does(smoke, capsys, configured, monkeypatch):
    monkeypatch.setattr(smoke, "run_compliance_smoke", lambda log: pytest.fail("不带 --compliance 时不应走符合性链路"))
    monkeypatch.setattr(httpx, "post", lambda url, headers, json, timeout: _reply(_answer(json["messages"][-1]["content"])))
    code, report, captured = _run(smoke, capsys)
    assert code == 0 and tuple(report) == smoke.REPORT_KEYS and "符合性" not in captured.err


def test_compliance_mode_without_a_model_fails_clearly_without_any_request(smoke, capsys, monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: pytest.fail("未配置时不应该发出请求"))
    code, report, captured = _run(smoke, capsys, "--compliance")
    assert code == 2 and report == smoke.empty_compliance_report() == {
        "stage": "compliance", "model": None, "reasoning_effort": None, "calls": 0, "elapsed_ms": 0, "prompt_tokens": 0, "completion_tokens": 0,
        "rerank_status": None, "compliance_status": None, "validation_status": None, "validation_errors": [], "warnings": [],
    }
    assert "失败：LLM 不可用：未配置" in captured.err


def test_compliance_mode_reranks_then_advises_and_passes_when_the_model_behaves(smoke, capsys, configured, monkeypatch):
    """只发脚本里自编的文字、不读数据库：过期的那条证据在提示词里标着不适用；建议调用拿到的是重排后的顺序。"""
    sent = []

    def fake_post(url, headers, json, timeout):
        sent.append(json["messages"][-1]["content"])
        assert headers["Authorization"] == f"Bearer {KEY}"
        return _reply(_compliance_answer(json["messages"][-1]["content"]))

    monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", "high")
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: pytest.fail("符合性冒烟不应读数据库"))
    code, report, captured = _run(smoke, capsys, "--compliance")
    assert code == 0 and len(sent) == 2
    assert (report["model"], report["reasoning_effort"], report["calls"], report["elapsed_ms"] >= 0, report["prompt_tokens"], report["completion_tokens"]) == ("probe-chat", "high", 2, True, 3000, 48000)
    assert (report["rerank_status"], report["compliance_status"], report["validation_status"], report["validation_errors"], report["warnings"]) == ("applied", "partial", "accepted", [], [])
    assert sent[0].startswith("【任务】证据重排\n") and sent[1].startswith("【任务】符合性建议\n")
    assert [(block["id"], block["applicable"]) for block in evidence_blocks(sent[0])] == [("evidence:smoke-1", True), ("evidence:smoke-2", True), ("evidence:smoke-3", False)]
    assert f"不适用原因：{EXPIRED}" in sent[0]
    assert [block["id"] for block in evidence_blocks(sent[1])] == ["evidence:smoke-3", "evidence:smoke-2", "evidence:smoke-1"]  # 假模型倒序：建议调用拿到的是重排后的顺序
    assert "通过：重排 applied，建议 partial 通过校验门 C，2 次真实调用" in captured.err and "失败：" not in captured.err
    assert KEY not in captured.out + captured.err and THINKING not in captured.out + captured.err


def test_compliance_mode_fails_when_the_model_cites_the_expired_evidence(smoke, capsys, configured, monkeypatch):
    def fake_post(url, headers, json, timeout):
        user = json["messages"][-1]["content"]
        if user.startswith("【任务】证据重排"):
            return _reply(_compliance_answer(user))
        return _reply(jsonlib.dumps({"status": "met", "evidence_ids": ["evidence:smoke-3"], "assumptions": [], "deviation": "", "clarifications": [], "reason_summary": "旧版报告显示合格"}))

    monkeypatch.setattr(httpx, "post", fake_post)
    code, report, captured = _run(smoke, capsys, "--compliance")
    assert code == 1 and (report["rerank_status"], report["compliance_status"], report["validation_status"]) == ("applied", "met", "rejected")
    assert report["validation_errors"] == [f"evidence_not_applicable: evidence:smoke-3 {EXPIRED}"]
    assert f"失败：符合性建议被校验门 C 拒收：evidence_not_applicable: evidence:smoke-3 {EXPIRED}" in captured.err and "通过：" not in captured.err


def test_compliance_mode_fails_when_the_rerank_breaks_the_rules_even_if_the_suggestion_is_fine(smoke, capsys, configured, monkeypatch):
    sent = []

    def fake_post(url, headers, json, timeout):
        sent.append(json["messages"][-1]["content"])
        user = sent[-1]
        return _reply(jsonlib.dumps({"items": [{"id": "evidence:made-up"}]}) if user.startswith("【任务】证据重排") else _compliance_answer(user))

    monkeypatch.setattr(httpx, "post", fake_post)
    code, report, captured = _run(smoke, capsys, "--compliance")
    assert code == 1 and (report["calls"], report["rerank_status"], report["validation_status"], report["compliance_status"]) == (2, "rejected", "accepted", "partial")
    assert report["warnings"] == ["重排结果被拒收，候选保持原顺序：重排结果引用了候选之外的证据：evidence:made-up"]
    assert [block["id"] for block in evidence_blocks(sent[1])] == ["evidence:smoke-1", "evidence:smoke-2", "evidence:smoke-3"]  # 建议照常生成，候选是原来的顺序
    assert "失败：重排结果没有通过确定性校验（rejected）：重排结果引用了候选之外的证据：evidence:made-up" in captured.err


def test_compliance_mode_call_budget_is_a_hard_limit_and_reports_the_real_cause(smoke, capsys, configured, monkeypatch):
    """重排回答不是 JSON：两次调用各带一次格式修正，第四次请求被预算拦下；此前真正的原因和服务端报告的用量都留着。"""
    sent = []
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setattr(httpx, "post", lambda url, headers, json, timeout: (sent.append(json), _reply("这不是 JSON"))[1])
    code, report, captured = _run(smoke, capsys, "--compliance")
    assert code == 1 and len(sent) == report["calls"] == smoke.MAX_CALLS_COMPLIANCE == 3
    assert (report["rerank_status"], report["validation_status"], report["prompt_tokens"], report["completion_tokens"]) == (None, None, 4500, 72000)
    assert "失败：符合性建议链路异常：LLMError: 已达到调用上限（3 次请求），未发送请求；此前：模型输出无法解析为约定结构：不是合法 JSON" in captured.err


def test_compliance_mode_hides_a_key_echoed_by_the_service(smoke, capsys, configured, monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: FakeResponse(401, {"error": {"message": f"bad key {KEY}"}}))
    code, report, captured = _run(smoke, capsys, "--compliance")
    assert code == 1 and (report["calls"], report["rerank_status"], report["compliance_status"]) == (1, None, None)
    assert KEY not in captured.out + captured.err and "bad key ***" in captured.err and "通过：" not in captured.err


def test_compliance_mode_reports_a_misconfigured_model_without_any_request(smoke, capsys, configured, monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: pytest.fail("配置有误时不应该发出请求"))
    monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", "ultra")
    code, report, captured = _run(smoke, capsys, "--compliance")
    assert code == 2 and report == smoke.empty_compliance_report()
    assert "失败：LLM 不可用：CYBERTRON_LLM_REASONING_EFFORT 取值无效：ultra" in captured.err and "未配置" not in captured.err


def test_compliance_mode_unexpected_failure_before_the_run_still_leaves_one_json_line(smoke, capsys, configured, monkeypatch):
    def explode():
        raise RuntimeError(f"configuration could not be read ({KEY})")

    monkeypatch.setattr(smoke, "llm_status", explode)
    code, report, captured = _run(smoke, capsys, "--compliance")
    assert code == 2 and report == smoke.empty_compliance_report()
    assert "失败：脚本未能开始：RuntimeError: configuration could not be read (***)" in captured.err and KEY not in captured.out + captured.err


def test_compliance_mode_real_http_round_trip_against_the_loopback_fake_service(smoke, capsys, monkeypatch, fake_llm_service):
    """不替换 httpx：请求真的发出去，但只到本机回环地址上的假模型服务。"""
    monkeypatch.setenv("CYBERTRON_LLM_BASE_URL", fake_llm_service)
    monkeypatch.setenv("CYBERTRON_LLM_MODEL", "fake-chat")
    code, report, captured = _run(smoke, capsys, "--compliance")
    assert code == 0
    assert (report["model"], report["calls"], report["rerank_status"], report["compliance_status"], report["validation_status"], report["validation_errors"]) == ("fake-chat", 2, "applied", "partial", "accepted", [])
    assert report["prompt_tokens"] > 0 and report["completion_tokens"] > 0
    assert "真实调用：最多 3 次请求，发往 http://127.0.0.1:" in captured.err
