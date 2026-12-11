"""隔离契约：测试进程不读 .env、不继承模型配置、不连外网；配置文件可以用 CYBERTRON_ENV_FILE 显式指定。"""
from __future__ import annotations

import asyncio
import os
import socket
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import server.embeddings.factory as embedding_factory
from conftest import CONFIG_PREFIX, NetworkBlocked, clear_app_config, is_loopback
from server.embeddings.factory import ENV_FILE_VARIABLE, env_file, load_env_file
from server.llm import llm_status
from server.llm.openai_compatible import OpenAICompatibleLLM
from server.main import app
from server.services.llm_extraction import UnitExtraction

SECRET = "probe-secret-7f3a"
PROBE = {
    "CYBERTRON_LLM_BASE_URL": "https://llm.example.invalid/v1",
    "CYBERTRON_LLM_MODEL": "probe-chat-model",
    "CYBERTRON_LLM_API_KEY": SECRET,
}
UNCONFIGURED = {"configured": False, "provider": None, "model": None, "note": "未配置 LLM：需要模型的抽取不会运行，上传或发起分析时会明确提示；可以显式选择规则通道，但隐含义务和表格参数可能漏抽。"}


@contextmanager
def restored_environ():
    """load_env_file() 直接写 os.environ、不经 monkeypatch；进出各恢复一次，读进来的探针值不会留给后面的测试。"""
    before = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


def write_env_file(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_root_env_file_is_read_when_nothing_is_specified(tmp_path, monkeypatch):
    root = tmp_path / "project"
    write_env_file(root / ".env", ["# 注释行", f"CYBERTRON_LLM_API_KEY={SECRET}", "CYBERTRON_LLM_MODEL=root-model", 'QUOTED="quoted value"'])
    monkeypatch.setattr(embedding_factory, "ROOT", root)
    with restored_environ():
        os.environ.pop(ENV_FILE_VARIABLE, None)
        assert env_file() == root / ".env"
        load_env_file()
        assert os.environ["CYBERTRON_LLM_API_KEY"] == SECRET and os.environ["CYBERTRON_LLM_MODEL"] == "root-model"
        assert os.environ["QUOTED"] == "quoted value" and "CYBERTRON_LLM_TIMEOUT" not in os.environ
    assert "QUOTED" not in os.environ


def test_explicitly_named_env_file_is_loaded_and_existing_variables_win(tmp_path, monkeypatch):
    root = tmp_path / "project"
    write_env_file(root / ".env", ["CYBERTRON_LLM_API_KEY=root-secret"])
    named = tmp_path / "elsewhere" / "test.env"
    write_env_file(named, ["CYBERTRON_LLM_MODEL=named-model", "CYBERTRON_LLM_MAX_TOKENS=1024"])
    monkeypatch.setattr(embedding_factory, "ROOT", root)
    with restored_environ():
        os.environ[ENV_FILE_VARIABLE] = str(named)
        assert env_file() == named
        load_env_file()
        assert os.environ["CYBERTRON_LLM_MODEL"] == "named-model" and os.environ["CYBERTRON_LLM_MAX_TOKENS"] == "1024"
        assert "CYBERTRON_LLM_API_KEY" not in os.environ  # 只认显式指定的文件，不再读项目根目录的 .env
        os.environ["CYBERTRON_LLM_MODEL"] = "shell-model"
        os.environ["CYBERTRON_LLM_MAX_TOKENS"] = "4096"
        load_env_file()
        assert (os.environ["CYBERTRON_LLM_MODEL"], os.environ["CYBERTRON_LLM_MAX_TOKENS"]) == ("shell-model", "4096")  # 已存在的环境变量优先


def test_missing_or_blank_env_file_loads_nothing_even_when_root_env_exists(tmp_path, monkeypatch):
    root = tmp_path / "project"
    write_env_file(root / ".env", [f"{key}={value}" for key, value in PROBE.items()])
    monkeypatch.setattr(embedding_factory, "ROOT", root)
    missing = tmp_path / "no-such-dir" / ".env"
    for value in (str(missing), "", str(root)):
        with restored_environ():
            os.environ[ENV_FILE_VARIABLE] = value  # 不存在的文件、留空、指向目录：都不加载，也不抛异常
            load_env_file()
            assert all(key not in os.environ for key in PROBE)
    with restored_environ():
        os.environ[ENV_FILE_VARIABLE] = f"  {missing}  "
        assert env_file() == missing


def test_blank_env_file_variable_means_no_config_file(tmp_path):
    with restored_environ():
        os.environ[ENV_FILE_VARIABLE] = "   "
        assert env_file() is None
        os.environ.pop(ENV_FILE_VARIABLE)
        assert env_file() == embedding_factory.ROOT / ".env"


def test_env_example_enables_no_model_and_carries_no_key():
    """示例配置会被原样复制成 .env：LLM 段必须保持注释状态，密钥位置只能放占位符。"""
    active = [line for line in (embedding_factory.ROOT / ".env.example").read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert active and not [line for line in active if line.startswith("CYBERTRON_LLM_")]
    for line in active:
        key, _, value = line.partition("=")
        if "KEY" in key:
            assert value == "" or "replace" in value.lower(), line


def test_process_never_reads_the_root_env_file(tmp_path, monkeypatch):
    """项目根目录放着带模型地址、模型名和密钥的 .env：测试进程里 LLM 仍然是"未配置"，密钥不出现在任何响应里。"""
    root = tmp_path / "project"
    write_env_file(root / ".env", [f"{key}={value}" for key, value in PROBE.items()])
    monkeypatch.setattr(embedding_factory, "ROOT", root)
    # 对照：这份 .env 是有效的，只要不禁用，启动时读进来 LLM 就变成"已配置"。
    with restored_environ():
        os.environ.pop(ENV_FILE_VARIABLE, None)
        load_env_file()
        assert llm_status()["configured"] is True and llm_status()["model"] == "probe-chat-model"
    assert llm_status() == UNCONFIGURED
    # 隔离 fixture 已经把配置文件指到一个不存在的路径。
    assert os.environ[ENV_FILE_VARIABLE] and not Path(os.environ[ENV_FILE_VARIABLE]).exists()
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "isolated.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    with TestClient(app) as client:  # lifespan 会调用 load_env_file()
        assert llm_status() == UNCONFIGURED
        settings = client.get("/api/settings/llm")
        assert settings.status_code == 200 and settings.json()["configured"] is False
        for leak in PROBE.values():
            assert leak not in settings.text
        assert client.get("/api/dashboard").json()["llm"]["configured"] is False
        assert next(item for item in client.get("/api/modules").json()["modules"] if item["key"] == "llm")["state"] == "unconfigured"
        assert client.post("/api/settings/llm/test").status_code == 503
    assert all(key not in os.environ for key in PROBE)


def test_connectivity_endpoint_cannot_reach_outside_the_machine(tmp_path, monkeypatch):
    """连通测试接口会真的发请求：测试进程里它到不了外网，也不会假装成功。"""
    monkeypatch.setenv("CYBERTRON_DB_PATH", str(tmp_path / "llm-test.db"))
    monkeypatch.setenv("CYBERTRON_EMBEDDING_PROVIDER", "local")
    for key, value in PROBE.items():
        monkeypatch.setenv(key, value)
    with TestClient(app) as client:
        assert client.get("/api/settings/llm").json()["configured"] is True
        with pytest.raises(NetworkBlocked, match="llm.example.invalid"):
            client.post("/api/settings/llm/test")


def test_every_test_starts_with_a_clean_configuration_and_a_private_database(tmp_path):
    """每个测试开始时，进程里只有三项 CYBERTRON_* 配置：临时目录里的数据库路径、指向不存在文件的配置文件路径，和关闭后台工作线程的线程数。"""
    assert {key: value for key, value in os.environ.items() if key.upper().startswith(CONFIG_PREFIX)} == {
        "CYBERTRON_DB_PATH": str(tmp_path / "default.db"), "CYBERTRON_ENV_FILE": str(tmp_path / "no-config-file" / ".env"), "CYBERTRON_JOB_WORKERS": "0",
    }
    assert not Path(os.environ["CYBERTRON_ENV_FILE"]).exists()
    with pytest.raises(NetworkBlocked):
        httpx.post("https://llm.example.invalid/v1/chat/completions", json={"model": "x"}, timeout=5)


def test_tests_that_never_set_a_database_path_stay_in_a_temporary_database(tmp_path):
    """忘记设置数据库路径的测试用的是自己临时目录里的库，碰不到正式库，测试之间也不共用同一个库文件。"""
    from server import db

    assert db.database_path() == tmp_path / "default.db" and db.database_path() != db.DEFAULT_DB
    with db.connect() as conn:
        conn.execute("CREATE TABLE probe (value TEXT)")
    assert (tmp_path / "default.db").exists()


def test_connections_to_non_loopback_addresses_fail():
    with pytest.raises(NetworkBlocked, match="192.0.2.1"):
        socket.create_connection(("192.0.2.1", 9), timeout=5)
    with socket.socket() as sock, pytest.raises(NetworkBlocked, match="2001:db8::1"):
        sock.connect(("2001:db8::1", 443))
    with pytest.raises(NetworkBlocked, match="llm.example.invalid"):
        socket.getaddrinfo("llm.example.invalid", 443)  # 主机名在域名解析这一步就拦下，不会发出 DNS 查询
    with pytest.raises(NetworkBlocked, match="192.0.2.1"):
        socket.getaddrinfo("192.0.2.1", 80)  # IP 字面量同样拦下：异步客户端会先解析再连接
    with pytest.raises(NetworkBlocked):
        httpx.get("http://llm.example.invalid/", timeout=5)


def test_configured_adapter_cannot_reach_a_real_service(monkeypatch):
    """测试里即使把模型地址配上，调用也到不了外部服务，而且不会被当成"可以重试的连接错误"。"""
    for key, value in PROBE.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(NetworkBlocked, match="llm.example.invalid"):
        OpenAICompatibleLLM().complete([{"role": "user", "content": "x"}], UnitExtraction)


def test_loopback_connections_are_still_allowed():
    assert is_loopback("127.0.0.1") and is_loopback("127.8.8.8") and is_loopback("::1") and is_loopback("localhost")
    assert not is_loopback("192.0.2.1") and not is_loopback("::ffff:192.0.2.1") and not is_loopback("llm.example.invalid") and not is_loopback(None)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            assert client.getpeername() == ("127.0.0.1", port)


def test_http_clients_do_not_tunnel_through_a_loopback_proxy(monkeypatch):
    """系统代理或 HTTP(S)_PROXY 常指向 127.0.0.1 上的本地代理，它能替请求出网，而连接它是回环连接、拦不住：测试期间一律不经过代理。"""
    with socket.socket() as proxy:
        proxy.bind(("127.0.0.1", 0))
        proxy.listen(1)
        proxy.settimeout(0.3)
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(key, f"http://127.0.0.1:{proxy.getsockname()[1]}")
        for call in (lambda: httpx.post("https://llm.example.invalid/v1/chat/completions", json={"model": "x"}, timeout=5), lambda: httpx.get("http://llm.example.invalid/", timeout=5)):
            with pytest.raises(NetworkBlocked, match="llm.example.invalid"):
                call()
        with pytest.raises(TimeoutError):  # 假代理没有收到任何连接
            proxy.accept()


class _UnconnectedSocket:
    """没有文件描述符的替身：守卫万一失效，后面的真实连接也会立刻报错，不会真的连出去。"""
    family, type, proto = socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP

    @staticmethod
    def fileno() -> int:
        return -1


def _event_loops_on_this_platform() -> list:
    loops = [asyncio.new_event_loop()]
    if sys.platform == "win32":
        loops.append(asyncio.SelectorEventLoop())  # Windows 上还有另一种事件循环实现，连接方式不同
    return loops


def _leaves(exception: BaseException) -> list[BaseException]:
    return exception.exceptions if isinstance(exception, BaseExceptionGroup) else [exception]


def test_asyncio_connections_to_non_loopback_addresses_fail():
    """Windows 上的 Proactor 事件循环用 overlapped I/O 连接、不经过 socket.socket.connect，目标是 IP 时也不做域名解析：事件循环这一层必须自己拦。"""
    for loop in _event_loops_on_this_platform():
        try:
            with pytest.raises(NetworkBlocked, match="192.0.2.1"):
                loop.run_until_complete(loop.sock_connect(_UnconnectedSocket(), ("192.0.2.1", 9)))
            with pytest.raises(NetworkBlocked, match="192.0.2.1"):
                loop.run_until_complete(loop.create_datagram_endpoint(asyncio.DatagramProtocol, remote_addr=("192.0.2.1", 9)))
        finally:
            loop.close()


def test_async_http_client_cannot_reach_outside_the_machine():
    async def call():
        async with httpx.AsyncClient(timeout=5) as client:
            await client.post("https://llm.example.invalid/v1/chat/completions", json={"model": "x"})

    with pytest.raises(Exception) as excinfo:  # 异步连接池会把守卫的异常包进 ExceptionGroup
        asyncio.run(call())
    assert [type(item) for item in _leaves(excinfo.value)] == [NetworkBlocked]
    assert "llm.example.invalid" in str(excinfo.value)


def test_asyncio_can_still_connect_to_loopback():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)

        def answer_once() -> None:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            with connection:
                connection.sendall(b"pong\n")

        threading.Thread(target=answer_once, daemon=True).start()

        async def ping() -> None:
            reader, writer = await asyncio.open_connection("127.0.0.1", listener.getsockname()[1])
            assert await asyncio.wait_for(reader.readline(), 5) == b"pong\n"
            writer.close()

        asyncio.run(asyncio.wait_for(ping(), 10))


SHELL_CONFIG = ("CYBERTRON_LLM_API_KEY", "CYBERTRON_EMBEDDING_API_KEY", "CYBERTRON_EXTRACT_MODE", "CYBERTRON_DB_PATH", "CYBERTRON_LLM_UNIT_CHARS")


def test_app_config_is_cleared_and_restored():
    shell, cleanup = pytest.MonkeyPatch(), pytest.MonkeyPatch()
    for key in SHELL_CONFIG:
        shell.setenv(key, f"shell-{key}")
    clear_app_config(cleanup)
    assert not [key for key in os.environ if key.upper().startswith(CONFIG_PREFIX)]  # 抽取模式、数据库路径也一起清掉，不只是模型和向量配置
    cleanup.undo()
    assert all(os.environ[key] == f"shell-{key}" for key in SHELL_CONFIG)
    shell.undo()


def test_settings_made_by_a_test_do_not_overwrite_the_restored_original():
    """conftest 先清、测试后设：两步共用一个撤销栈并按逆序撤回，启动 pytest 的 shell 里的原值在测试结束后原样回来。"""
    stack = pytest.MonkeyPatch()
    stack.setenv("CYBERTRON_LLM_API_KEY", "original-secret")
    clear_app_config(stack)
    stack.setenv("CYBERTRON_LLM_API_KEY", "test-value")
    assert os.environ["CYBERTRON_LLM_API_KEY"] == "test-value"
    stack.undo()
    assert "CYBERTRON_LLM_API_KEY" not in os.environ
