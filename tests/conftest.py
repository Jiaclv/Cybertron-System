"""pytest 全局隔离，对所有测试自动生效：

- 测试进程不读任何 .env：配置文件被指到一个不存在的路径（CYBERTRON_ENV_FILE）；
- 不继承启动 pytest 的 shell 里的任何应用配置：所有 CYBERTRON_* 环境变量一律清掉，测试结束后还原；
  数据库默认落在本测试自己的临时目录，忘记设置数据库路径的测试也碰不到正式库；
- 测试期间连接非本机回环地址直接抛错，HTTP 客户端也不经过任何代理（回环地址上的本地代理会把请求转发到外网），
  漏掉替身的调用不会真的打到外部服务；
- 分析任务的后台工作线程默认不启动（CYBERTRON_JOB_WORKERS=0）：任务由测试用 server.jobs.run_job 同步驱动，结果确定；
  shell 里残留的线程数配置也不会让任务在测试背后自己跑起来。

各测试需要的配置继续用 monkeypatch 自己设置：清理和设置共用同一个撤销栈，测试结束时按逆序还原，不会互相覆盖。
"""
from __future__ import annotations

import functools
import ipaddress
import os
import socket
from typing import Iterator

import pytest

CONFIG_PREFIX = "CYBERTRON_"
_BLOCKED = "测试期间禁止连接非本机地址 {host}；需要模型返回请用 tests/fakes.py 的 FakeLLM 或替换 httpx.post"


class NetworkBlocked(RuntimeError):
    """测试期间尝试连接非本机回环地址。

    继承 RuntimeError 而不是 OSError：HTTP 客户端不会把它包装成"可以重试的连接错误"，调用会立刻并且明确地失败。
    """


def _host_text(host) -> str:
    return (host.decode("ascii", "replace") if isinstance(host, bytes) else str(host or "")).strip().strip("[]")


def is_loopback(host) -> bool:
    value = _host_text(host).rstrip(".").lower()
    if value == "localhost" or value.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False  # 解析不出 IP 的主机名不是回环地址
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_loopback or bool(mapped and mapped.is_loopback)


def _check(address) -> None:
    host = address[0] if isinstance(address, tuple) else address
    if not is_loopback(host):
        raise NetworkBlocked(_BLOCKED.format(host=host))


def clear_app_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """清掉进程里所有 CYBERTRON_* 配置，一个不留。

    启动 pytest 的 shell 里可能留着模型或向量配置、抽取模式，甚至正式库的路径，任何一个都会让测试结果跟着 shell 变。
    monkeypatch 撤销时按逆序还原，所以测试内自己 setenv 的值会先被撤回。
    """
    for key in list(os.environ):
        if key.upper().startswith(CONFIG_PREFIX):
            monkeypatch.delenv(key)


def block_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """只放行本机回环地址。同步连接、asyncio 连接和域名解析三处都拦，缺一处就有一条绕过去的路。"""
    from asyncio import base_events, proactor_events, selector_events

    def guarded(method):
        @functools.wraps(method)
        def connect(self, address, *args, **kwargs):
            _check(address)
            return method(self, address, *args, **kwargs)

        return connect

    # 同步连接：socket.create_connection、urllib、requests、同步 httpx 最终都走这里（ssl.SSLSocket 也经它）。
    monkeypatch.setattr(socket.socket, "connect", guarded(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guarded(socket.socket.connect_ex))

    # asyncio：Windows 上的 Proactor 事件循环用 overlapped I/O 连接，不经过 socket.socket.connect，
    # 目标是 IP 字面量时也不做域名解析，所以事件循环这一层必须自己拦。
    def guarded_sock_connect(method):
        @functools.wraps(method)
        async def sock_connect(self, sock, address):
            _check(address)
            return await method(self, sock, address)

        return sock_connect

    def guarded_datagram_endpoint(method):
        @functools.wraps(method)
        async def create_datagram_endpoint(self, protocol_factory, local_addr=None, remote_addr=None, **kwargs):
            if remote_addr is not None:
                _check(remote_addr)
            return await method(self, protocol_factory, local_addr, remote_addr, **kwargs)

        return create_datagram_endpoint

    loop_classes = (base_events.BaseEventLoop, selector_events.BaseSelectorEventLoop, proactor_events.BaseProactorEventLoop)
    for loop_class in loop_classes:
        monkeypatch.setattr(loop_class, "sock_connect", guarded_sock_connect(loop_class.sock_connect))
        monkeypatch.setattr(loop_class, "create_datagram_endpoint", guarded_datagram_endpoint(loop_class.create_datagram_endpoint))

    # 域名解析：非回环的主机名在这一步就拦下，因为解析本身就要出网。
    getaddrinfo = socket.getaddrinfo

    @functools.wraps(getaddrinfo)
    def guarded_getaddrinfo(host, *args, **kwargs):
        if _host_text(host) and not is_loopback(host):
            _check((host, None))
        return getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)


def reset_provider_cache() -> None:
    """工厂按环境变量签名缓存实例；测试之间不留上一个配置（可能带密钥）的实例。"""
    from server.embeddings import factory as embedding_factory
    from server.llm import factory as llm_factory

    for module in (embedding_factory, llm_factory):
        module._provider = None
        module._signature = None


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path) -> Iterator[None]:
    from server.embeddings.factory import ENV_FILE_VARIABLE

    clear_app_config(monkeypatch)
    # 数据库默认落在本测试自己的临时目录：忘记设置数据库路径的测试也碰不到正式库，测试之间也不共用同一个库文件。
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "default.db"))
    monkeypatch.setenv(ENV_FILE_VARIABLE, str(tmp_path / "no-config-file" / ".env"))
    monkeypatch.setenv("CYBERTRON_JOB_WORKERS", "0")  # 不启动分析任务的工作线程；需要真实线程的用例自己改回 1
    block_external_network(monkeypatch)
    # 本机的系统代理（Windows 注册表）或 HTTP(S)_PROXY 常指向 127.0.0.1 上的本地代理：httpx 会把外网请求交给它转发，
    # 而连接代理本身是回环连接，回环检查拦不住。NO_PROXY=* 让 HTTP 客户端不经过任何代理，直连目标后被上面的检查拦下。
    # 大小写各设一次：Windows 的环境变量名不分大小写，类 Unix 上 httpx 两种写法都认。
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "*")
    reset_provider_cache()
    yield
    reset_provider_cache()
