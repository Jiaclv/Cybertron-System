"""密钥不该跟着错误消息、界面字段或报告离开后端。这里集中两件小事：遮蔽错误消息里的密钥，给界面看的服务地址去掉凭据。"""
from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit


def redact_secret(text: str, secret: str) -> str:
    """把 text 里出现的密钥换成 ***。服务端的错误消息和非 JSON 响应都可能回显请求里的凭据。"""
    return text.replace(secret, "***") if secret else text


def display_url(url: str) -> str:
    """给界面和报告看的服务地址：去掉用户信息和查询串，那里可能写着凭据。发请求仍然用原始地址。

    地址格式不对、取不出主机名时返回空串：宁可界面上不显示，也不把可能带着凭据的原文返回出去。
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    return urlunsplit((parts.scheme, f"{host}:{port}" if port else host, parts.path, "", ""))
