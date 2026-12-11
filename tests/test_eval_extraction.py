"""评测脚本的失败语义：请求的模式需要模型而模型不可用时明确失败，不创建任何数据库，也不退回规则通道；抽取中途失败同样明确退出。

脚本按路径加载（scripts/ 不是包）。它直接写 os.environ、不经 monkeypatch，所以每个调用 main() 的用例都用 restored_environ 包住。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from server.llm.base import LLMError
from fakes import FakeLLM

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "eval_extraction.py"
GOLD = {"requirements": [{"quote": "投标人应提供型式试验报告。", "mandatory": False}]}
DOCUMENT = "技术规范\n1.1 投标人应提供型式试验报告。\n"


@contextmanager
def restored_environ():
    before = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


@pytest.fixture(scope="module")
def evaluation():
    spec = importlib.util.spec_from_file_location("eval_extraction", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def inputs(tmp_path) -> tuple[Path, Path, Path]:
    """金标文件、待评测文档和结果输出路径。输出指到临时目录，不在仓库的 evaluation/results/ 下留文件。"""
    gold, document, output = tmp_path / "gold.json", tmp_path / "技术规范.txt", tmp_path / "result.json"
    gold.write_text(json.dumps(GOLD, ensure_ascii=False), encoding="utf-8")
    document.write_text(DOCUMENT, encoding="utf-8")
    return gold, document, output


def run(evaluation, monkeypatch, gold, document, *arguments) -> int:
    monkeypatch.setattr(sys, "argv", ["eval_extraction.py", "--gold", str(gold), "--document", str(document), "--output", str(document.parent / "result.json"), *arguments])
    with restored_environ():
        return evaluation.main()


@pytest.mark.parametrize("mode", ["llm", "hybrid", "rules,llm,hybrid"])
def test_a_model_mode_without_a_model_fails_before_any_database_is_created(evaluation, monkeypatch, capsys, inputs, mode):
    gold, document, output = inputs
    for key in ("CYBERTRON_LLM_BASE_URL", "CYBERTRON_LLM_MODEL", "CYBERTRON_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(evaluation, "init_database", lambda: pytest.fail("模型不可用时不应创建数据库"))
    monkeypatch.setattr(evaluation, "run_extraction", lambda *args, **kwargs: pytest.fail("模型不可用时不应有任何抽取，包括规则通道"))
    assert run(evaluation, monkeypatch, gold, document, "--modes", mode) == evaluation.EXIT_UNAVAILABLE == 2
    captured = capsys.readouterr()
    assert captured.out.startswith("失败：") and "LLM 未配置" in captured.out and "不会自动退回规则通道" in captured.out
    assert not Path(os.environ["CYBERTRON_DB_PATH"]).exists() and not output.exists()


def test_a_misconfigured_model_is_reported_with_the_cause_and_nothing_starts(evaluation, monkeypatch, capsys, inputs):
    gold, document, output = inputs
    for key, value in {"CYBERTRON_LLM_BASE_URL": "https://llm.example.invalid/v1", "CYBERTRON_LLM_MODEL": "probe-chat", "CYBERTRON_LLM_REASONING_EFFORT": "ultra"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(evaluation, "init_database", lambda: pytest.fail("配置有误时不应创建数据库"))
    assert run(evaluation, monkeypatch, gold, document, "--modes", "llm") == 2
    captured = capsys.readouterr()
    assert captured.out.startswith("失败：模型配置有误，评测没有开始：") and "CYBERTRON_LLM_REASONING_EFFORT 取值无效：ultra" in captured.out and "未配置" not in captured.out
    assert not Path(os.environ["CYBERTRON_DB_PATH"]).exists() and not output.exists()


def test_a_failing_model_call_ends_the_evaluation_instead_of_falling_back_to_rules(evaluation, monkeypatch, capsys, inputs):
    gold, document, output = inputs
    fake = FakeLLM(lambda user: (_ for _ in ()).throw(LLMError("模型服务返回 503")))
    monkeypatch.setattr(evaluation, "get_llm", lambda: fake)
    assert run(evaluation, monkeypatch, gold, document, "--modes", "hybrid") == 1
    captured = capsys.readouterr()
    assert captured.out.startswith("失败：模式 hybrid 的抽取没有完成，评测中止：第 1 个单元调用失败：模型服务返回 503")
    assert not output.exists()  # 没有用规则通道的成绩冒充 hybrid 的结果
    assert fake.calls  # 模型确实被调用过（失败来自模型），而不是被悄悄换成了规则通道


def test_rules_only_evaluation_still_runs_without_a_model(evaluation, monkeypatch, capsys, inputs):
    gold, document, output = inputs
    for key in ("CYBERTRON_LLM_BASE_URL", "CYBERTRON_LLM_MODEL", "CYBERTRON_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    assert run(evaluation, monkeypatch, gold, document, "--modes", "rules") == 0
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["model"] is None and list(result["results"]) == ["rules"]
    assert result["results"]["rules"]["predictions"] >= 1 and result["results"]["rules"]["tp"] == 1
    assert "rules" in capsys.readouterr().out
    assert not Path(os.environ["CYBERTRON_DB_PATH"]).exists()  # 评测用的是脚本自己的临时库，不是隔离夹具给的默认库


def test_the_evaluation_passes_the_document_name_to_the_extraction(evaluation, monkeypatch, capsys, inputs):
    """评测调用的抽取带着文档的文件名：发给模型的消息第一行才拿得到文档标识。"""
    gold, document, output = inputs
    calls = []

    def recording(*args, **kwargs) -> dict:
        calls.append((args, kwargs))
        return {"stats": {"llm_accepted": 0, "llm_rejected": 0}}

    monkeypatch.setattr(evaluation, "run_extraction", recording)
    monkeypatch.setattr(evaluation, "list_requirements", lambda conn: [])
    assert run(evaluation, monkeypatch, gold, document, "--modes", "rules") == 0
    (args, kwargs), = calls
    assert kwargs == {"document_name": document.name} and document.name == "技术规范.txt" and len(args) == 5
    assert json.loads(output.read_text(encoding="utf-8"))["document"] == "技术规范.txt"
