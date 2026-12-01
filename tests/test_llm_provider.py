"""LLM 适配器契约：用假 httpx.post 验证请求格式、重试、格式修复和各类失败的分类。"""
from __future__ import annotations

import json as jsonlib

import pytest

from server.llm.base import LLMError, LLMTransientError
from server.llm.factory import get_llm, llm_status
from server.llm.openai_compatible import OpenAICompatibleLLM
from server.services.llm_extraction import UnitExtraction

PAYLOAD = {"verdicts": [{"block_id": "b1", "verdict": "requirement"}], "requirements": []}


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


def _chat(content: str, finish: str = "stop", usage=(100, 40)) -> dict:
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}], "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}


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
