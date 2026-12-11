"""LLM 适配器契约：用假 httpx.post 验证请求格式、思考深度、重试、格式修复、调用预算和各类失败的分类。"""
from __future__ import annotations

import inspect
import json as jsonlib
import re

import pytest

from server.llm.base import LLMError, LLMTransientError
from server.llm.factory import get_llm, llm_status
from server.llm.openai_compatible import REASONING_EFFORTS, OpenAICompatibleLLM
from server.services.llm_extraction import UnitExtraction

PAYLOAD = {"verdicts": [{"block_id": "b1", "verdict": "requirement"}], "requirements": []}
THINKING = "（模型的内部思考）先逐块判断，再决定要不要输出需求……"
MESSAGE = [{"role": "user", "content": "x"}]


@pytest.fixture()
def configured(monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("CYBERTRON_LLM_MODEL", "demo-chat")
    monkeypatch.setenv("CYBERTRON_LLM_API_KEY", "secret-key")
    monkeypatch.setenv("CYBERTRON_LLM_RETRIES", "2")
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    import server.llm.factory as factory

    factory._signature = None
    yield
    factory._signature = None


def _response(status: int, payload: dict | str):
    class FakeResponse:
        status_code = status
        text = payload if isinstance(payload, str) else jsonlib.dumps(payload)

        def json(self):
            if isinstance(payload, str):
                raise ValueError("not json")
            return payload

    return FakeResponse()


def _chat(content: str, finish: str = "stop", usage=(100, 40), **message_extra) -> dict:
    return {"choices": [{"message": {"content": content, **message_extra}, "finish_reason": finish}], "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}


def test_unconfigured_is_reported_honestly(monkeypatch):
    monkeypatch.delenv("CYBERTRON_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("CYBERTRON_LLM_MODEL", raising=False)
    import server.llm.factory as factory

    factory._signature = None
    assert get_llm() is None
    status = llm_status()
    assert status["configured"] is False and "未配置" in status["note"]
    with pytest.raises(LLMError, match="请先配置"):
        OpenAICompatibleLLM()
    factory._signature = None


def test_request_format_and_structured_parse(configured, monkeypatch):
    import httpx

    calls = []

    def fake_post(url, headers, json, timeout):
        calls.append((url, headers, json, timeout))
        return _response(200, _chat(f"```json\n{jsonlib.dumps(PAYLOAD)}\n```"))

    monkeypatch.setattr(httpx, "post", fake_post)
    llm = get_llm()
    assert isinstance(llm, OpenAICompatibleLLM) and llm.model == "demo-chat"
    response = llm.complete([{"role": "user", "content": "x"}], UnitExtraction)
    assert response.parsed.verdicts[0].block_id == "b1" and (response.prompt_tokens, response.completion_tokens) == (100, 40)
    url, headers, body, timeout = calls[0]
    assert url == "https://llm.example/v1/chat/completions"
    assert headers["Authorization"] == "Bearer secret-key"
    assert body["model"] == "demo-chat" and body["temperature"] == 0 and body["response_format"] == {"type": "json_object"}
    assert body["reasoning_effort"] == "max" and body["max_tokens"] == 4096
    assert timeout == 120.0
    assert llm_status()["configured"] is True


def test_invalid_json_is_repaired_once_with_error_feedback(configured, monkeypatch):
    import httpx

    replies = iter([_response(200, _chat("这不是 JSON")), _response(200, _chat(jsonlib.dumps(PAYLOAD)))])
    bodies = []

    def fake_post(url, headers, json, timeout):
        bodies.append(json)
        return next(replies)

    monkeypatch.setattr(httpx, "post", fake_post)
    response = get_llm().complete([{"role": "user", "content": "x"}], UnitExtraction)
    assert response.parsed.verdicts[0].verdict == "requirement"
    assert len(bodies) == 2 and bodies[1]["messages"][-1]["content"].startswith("上面的输出不符合约定的 JSON 结构")
    assert bodies[1]["messages"][-2]["content"] == "这不是 JSON"
    assert response.prompt_tokens == 200


def test_transient_errors_are_retried_then_raised(configured, monkeypatch):
    import httpx

    replies = iter([_response(503, "busy"), _response(429, {"error": {"message": "slow down"}}), _response(200, _chat(jsonlib.dumps(PAYLOAD)))])

    def fake_post(url, headers, json, timeout):
        return next(replies)

    monkeypatch.setattr(httpx, "post", fake_post)
    assert get_llm().complete([{"role": "user", "content": "x"}], UnitExtraction).parsed is not None
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: (_ for _ in ()).throw(httpx.ConnectError("down")))
    with pytest.raises(LLMError, match="已重试 2 次"):
        get_llm().complete([{"role": "user", "content": "x"}], UnitExtraction)


def test_non_transient_failures_are_not_retried(configured, monkeypatch):
    import httpx

    attempts = []

    def fake_post(url, headers, json, timeout):
        attempts.append(1)
        return _response(401, {"error": {"message": "bad key"}})

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(LLMError, match="401.*bad key") as excinfo:
        get_llm().complete([{"role": "user", "content": "x"}])
    assert not isinstance(excinfo.value, LLMTransientError) and len(attempts) == 1
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _response(200, _chat("truncated", finish="length")))
    with pytest.raises(LLMError, match="截断"):
        get_llm().complete([{"role": "user", "content": "x"}])
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _response(200, _chat("   ")))
    with pytest.raises(LLMError, match="空内容"):
        get_llm().complete([{"role": "user", "content": "x"}])


def test_structured_output_that_never_validates_is_an_error(configured, monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _response(200, _chat('{"verdicts": "oops"}')))
    with pytest.raises(LLMError, match="无法解析为约定结构"):
        get_llm().complete([{"role": "user", "content": "x"}], UnitExtraction)


def test_reasoning_effort_defaults_to_max_and_can_be_lowered_or_omitted(configured, monkeypatch):
    import httpx

    bodies = []

    def fake_post(url, headers, json, timeout):
        bodies.append(json)
        return _response(200, _chat(jsonlib.dumps(PAYLOAD)))

    monkeypatch.setattr(httpx, "post", fake_post)
    get_llm().complete(MESSAGE, UnitExtraction)
    assert bodies[-1]["reasoning_effort"] == "max"  # 未设置 → max
    for effort in REASONING_EFFORTS:
        monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", effort)
        get_llm().complete(MESSAGE, UnitExtraction)
        assert bodies[-1]["reasoning_effort"] == effort
    monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", "")
    get_llm().complete(MESSAGE, UnitExtraction)  # 设为空字符串 → 请求里不带 reasoning_effort
    assert "reasoning_effort" not in bodies[-1] and set(bodies[-1]) == {"model", "messages", "temperature", "max_tokens", "response_format"}
    monkeypatch.delenv("CYBERTRON_LLM_REASONING_EFFORT")
    assert get_llm().reasoning_effort == "max"  # "未设置"与"设为空串"缓存键不同，实例随之重建
    assert llm_status()["reasoning_effort"] == "max"


def test_invalid_reasoning_effort_is_reported_on_every_call_and_never_returns_a_stale_provider(configured, monkeypatch):
    good = get_llm()
    assert isinstance(good, OpenAICompatibleLLM)  # 先按有效配置建好一个实例
    monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", "ultra")
    for _ in range(3):  # 报错不只在第一次：出错的那份配置不进缓存，也不会变成"未配置"
        status = llm_status()
        assert status == {"configured": False, "provider": None, "model": None, "error": status["error"]}
        assert "取值无效：ultra" in status["error"]
        with pytest.raises(LLMError, match="取值无效：ultra"):
            get_llm()
    monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", "")
    assert llm_status()["reasoning_effort"] is None and llm_status()["configured"] is True
    assert get_llm() is not good  # 不是上一个配置留下的实例


def test_malformed_numeric_settings_are_reported_on_every_call(configured, monkeypatch):
    for variable, raw in (("CYBERTRON_LLM_TIMEOUT", "600s"), ("CYBERTRON_LLM_MAX_TOKENS", "0"), ("CYBERTRON_LLM_RETRIES", "-1"), ("CYBERTRON_LLM_TEMPERATURE", "warm")):
        monkeypatch.setenv(variable, raw)
        for _ in range(2):
            status = llm_status()
            assert status["configured"] is False and status["error"].startswith(f"{variable} 取值无效：{raw}") and "note" not in status
            with pytest.raises(LLMError, match=f"{variable} 取值无效：{raw}"):
                get_llm()
        monkeypatch.delenv(variable)
    assert llm_status()["configured"] is True


def test_reasoning_content_is_never_kept_or_returned(configured, monkeypatch):
    import dataclasses

    import httpx

    sent = []

    def fake_post(url, headers, json, timeout):
        sent.append(json)
        return _response(200, _chat(jsonlib.dumps(PAYLOAD), usage=(12, 480), role="assistant", reasoning_content=THINKING))

    monkeypatch.setattr(httpx, "post", fake_post)
    response = get_llm().complete(MESSAGE, UnitExtraction)
    assert response.content == jsonlib.dumps(PAYLOAD) and response.parsed.verdicts[0].block_id == "b1"
    assert (response.prompt_tokens, response.completion_tokens) == (12, 480)  # 用量按服务端口径照记，思考 token 已含在内
    assert THINKING not in jsonlib.dumps(dataclasses.asdict(response), ensure_ascii=False, default=repr)
    assert not [name for name in vars(response) if "reasoning" in name]  # 结果对象上没有装思考内容的字段


def test_format_repair_feeds_back_only_the_answer_not_the_thinking(configured, monkeypatch):
    import httpx

    sent = []
    replies = iter([_response(200, _chat("这不是 JSON", reasoning_content=THINKING)), _response(200, _chat(jsonlib.dumps(PAYLOAD)))])

    def fake_post(url, headers, json, timeout):
        sent.append(json)
        return next(replies)

    monkeypatch.setattr(httpx, "post", fake_post)
    response = get_llm().complete(MESSAGE, UnitExtraction)
    assert response.parsed.verdicts[0].verdict == "requirement" and len(sent) == 2
    assert sent[1]["messages"][-2] == {"role": "assistant", "content": "这不是 JSON"}
    assert THINKING not in jsonlib.dumps(sent, ensure_ascii=False) and THINKING not in response.content


def test_thinking_without_an_answer_is_an_empty_response_and_the_thinking_stays_out_of_the_error(configured, monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _response(200, _chat("", reasoning_content=THINKING)))
    with pytest.raises(LLMError) as excinfo:
        get_llm().complete(MESSAGE, UnitExtraction)
    assert "空内容" in str(excinfo.value) and THINKING not in str(excinfo.value)
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _response(200, _chat("", finish="length", reasoning_content=THINKING)))
    with pytest.raises(LLMError) as excinfo:
        get_llm().complete(MESSAGE)
    assert "截断" in str(excinfo.value) and "CYBERTRON_LLM_MAX_TOKENS" in str(excinfo.value) and THINKING not in str(excinfo.value)


def test_status_reports_tuning_without_the_key(configured, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_REASONING_EFFORT", "high")
    monkeypatch.setenv("CYBERTRON_LLM_TIMEOUT", "300")
    monkeypatch.setenv("CYBERTRON_LLM_MAX_TOKENS", "32768")
    status = llm_status()
    assert (status["configured"], status["reasoning_effort"], status["timeout"], status["max_tokens"]) == (True, "high", 300.0, 32768)
    assert status["api_key_configured"] is True and "secret-key" not in jsonlib.dumps(status)


def test_status_reports_the_service_address_without_embedded_credentials(configured, monkeypatch):
    monkeypatch.setenv("CYBERTRON_LLM_BASE_URL", "http://apiuser:url-secret@127.0.0.1:9/v1?key=url-secret")
    llm = get_llm()
    assert llm.base_url == "http://apiuser:url-secret@127.0.0.1:9/v1?key=url-secret"  # 发请求仍用配置里的原始地址
    assert llm.describe()["base_url"] == "http://127.0.0.1:9/v1"
    assert "url-secret" not in jsonlib.dumps(llm_status()) and "apiuser" not in jsonlib.dumps(llm_status())


def test_server_error_messages_never_carry_the_key(configured, monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _response(401, {"error": {"message": "invalid api key: secret-key"}}))
    with pytest.raises(LLMError, match=r"401.*invalid api key: \*\*\*") as excinfo:
        get_llm().complete(MESSAGE)
    assert "secret-key" not in str(excinfo.value)
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _response(403, "Forbidden: Bearer secret-key"))  # 非 JSON 的错误响应同样遮蔽
    with pytest.raises(LLMError, match=r"403.*Bearer \*\*\*") as excinfo:
        get_llm().complete(MESSAGE)
    assert "secret-key" not in str(excinfo.value)


def test_failed_calls_report_the_usage_the_service_already_returned(configured, monkeypatch):
    import httpx

    monkeypatch.setenv("CYBERTRON_LLM_RETRIES", "0")
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _response(200, _chat("这不是 JSON")))
    with pytest.raises(LLMError, match="无法解析为约定结构") as excinfo:
        get_llm().complete(MESSAGE, UnitExtraction)
    assert (excinfo.value.prompt_tokens, excinfo.value.completion_tokens) == (200, 80)  # 首次和格式修正两次响应的用量
    assert (LLMError("没有用量信息").prompt_tokens, LLMError("没有用量信息").completion_tokens) == (0, 0)


def test_non_retryable_failure_keeps_the_earlier_cause(configured, monkeypatch):
    import httpx

    replies = iter([_response(503, "busy"), _response(401, {"error": {"message": "bad key"}})])

    def fake_post(url, headers, json, timeout):
        return next(replies)

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(LLMError, match="401.*bad key；此前：模型服务返回 503"):
        get_llm().complete(MESSAGE)


def test_request_budget_counts_repairs_and_retries_and_blocks_further_requests(configured, monkeypatch):
    import httpx

    sent = []

    def fake_post(url, headers, json, timeout):
        sent.append(json)
        return _response(200, _chat("这不是 JSON" if len(sent) == 1 else jsonlib.dumps(PAYLOAD)))

    monkeypatch.setattr(httpx, "post", fake_post)
    llm = get_llm()
    assert llm.max_requests is None and llm.requests == 0  # 默认不设预算
    llm.max_requests = 2
    assert llm.complete(MESSAGE, UnitExtraction).parsed.verdicts[0].block_id == "b1"
    assert llm.requests == len(sent) == 2  # 首次调用和格式修正都计入

    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: (sent.append(1), _response(503, "busy"))[1])
    llm = OpenAICompatibleLLM()
    llm.retries, llm.max_requests = 2, 1
    with pytest.raises(LLMError, match="调用上限.*未发送请求；此前：模型服务返回 503") as excinfo:
        llm.complete(MESSAGE, UnitExtraction)
    assert not isinstance(excinfo.value, LLMTransientError) and llm.requests == 1 and len(sent) == 3  # 只发出了第一次请求，失败后的重试被预算拦下；拦下的消息里带着真正的原因

    # 连续两份输出都不合结构、修正又用完了预算：报的是"无法解析"，不是只有"达到上限"，而且已经产生的用量不丢。
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _response(200, _chat("这不是 JSON")))
    llm = OpenAICompatibleLLM()
    llm.max_requests = 2
    with pytest.raises(LLMError, match="调用上限.*未发送请求；此前：模型输出无法解析为约定结构") as excinfo:
        llm.complete(MESSAGE, UnitExtraction)
    assert llm.requests == 2 and (excinfo.value.prompt_tokens, excinfo.value.completion_tokens) == (200, 80)


def test_every_setting_the_adapter_reads_is_part_of_the_cache_signature():
    """适配器新读一个环境变量却忘了登记到 _KEYS 时，改了配置后 llm_status() 还会报旧值——这里让它过不了。"""
    import server.llm.factory as factory

    read_by_adapter = set(re.findall(r"CYBERTRON_LLM_[A-Z_]+", inspect.getsource(OpenAICompatibleLLM)))
    assert read_by_adapter and read_by_adapter == set(factory._KEYS)
