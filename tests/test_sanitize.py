"""server/sanitize.py：密钥遮蔽，以及给界面和报告看的服务地址。"""
from __future__ import annotations

import pytest

from server.sanitize import display_url, redact_secret


def test_secret_is_replaced_wherever_it_appears():
    assert redact_secret("invalid api key: sk-abc123 for key sk-abc123", "sk-abc123") == "invalid api key: *** for key ***"
    assert redact_secret("没有密钥的消息", "") == "没有密钥的消息"
    assert redact_secret("nothing to replace", "sk-abc123") == "nothing to replace"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://api.example.invalid/v1", "https://api.example.invalid/v1"),
        ("http://apiuser:url-secret@127.0.0.1:9/v1?key=url-secret", "http://127.0.0.1:9/v1"),
        ("http://apiuser@host/v1#token", "http://host/v1"),
        ("https://HOST:8443/v1/", "https://host:8443/v1/"),
        ("http://[::1]:9/v1?x=1", "http://[::1]:9/v1"),
        ("http://127.0.0.1:not-a-port/v1?key=x", "http://127.0.0.1/v1"),
        ("", ""),
        ("apiuser:pass@host/v1?key=x", ""),  # 取不出主机名：宁可不显示，也不把可能带着凭据的原文返回出去
    ],
)
def test_display_url_drops_credentials_and_keeps_the_rest(url, expected):
    assert display_url(url) == expected
