from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from tgsearch_mcp import __version__, server
from tgsearch_mcp.http import (
    BearerAuthMiddleware,
    HttpConfigError,
    HttpSettings,
    RateLimiter,
    ToolAuditMiddleware,
    build_http_app,
    emit_event,
    load_http_settings,
    validate_http_settings,
)
from tgsearch_mcp.cli import build_parser
from mcp.shared.exceptions import MCPError

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "t" * 40


@pytest.fixture(autouse=True)
def restore_middleware():
    original = list(server.mcp.middleware)
    yield
    server.mcp.middleware[:] = original


def serve_args(**overrides):
    defaults = dict(
        transport="streamable-http",
        host="127.0.0.1",
        port=8788,
        path="/mcp",
        stateless_http=False,
        json_response=True,
        allowed_host=None,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def make_settings(tmp_path, **overrides):
    args = serve_args(**{k: v for k, v in overrides.items() if k in serve_args().__dict__})
    env = {k: v for k, v in overrides.items() if k not in serve_args().__dict__}
    return load_http_settings(args, env=env)


# --------------------------------------------------------------------------- #
# Unit: CLI and settings validation
# --------------------------------------------------------------------------- #


def test_cli_serve_defaults_and_flags():
    parser = build_parser()
    args = parser.parse_args(["serve"])
    assert args.transport == "stdio"
    assert args.host == "127.0.0.1"
    assert args.port == 8788
    assert args.path == "/mcp"
    assert args.json_response is True
    assert args.stateless_http is False

    args = parser.parse_args(
        [
            "serve",
            "--transport",
            "streamable-http",
            "--host",
            "0.0.0.0",
            "--port",
            "9000",
            "--path",
            "/custom",
            "--no-json-response",
            "--stateless-http",
            "--allowed-host",
            "a:1",
            "--allowed-host",
            "b:2",
        ]
    )
    assert args.transport == "streamable-http"
    assert args.host == "0.0.0.0"
    assert args.port == 9000
    assert args.path == "/custom"
    assert args.json_response is False
    assert args.stateless_http is True
    assert args.allowed_host == ["a:1", "b:2"]


def test_non_loopback_requires_token(tmp_path):
    with pytest.raises(HttpConfigError, match="non-loopback"):
        make_settings(tmp_path, host="0.0.0.0")
    with pytest.raises(HttpConfigError, match="non-loopback"):
        make_settings(tmp_path, host="192.168.1.10")
    settings = make_settings(tmp_path, host="0.0.0.0", TGSEARCH_HTTP_TOKEN=TOKEN)
    assert settings.auth_mode == "bearer"
    assert settings.token == TOKEN


def test_loopback_without_token_allowed():
    settings = make_settings(Path("."))
    assert settings.auth_mode == "none"
    assert settings.allowed_hosts == ["127.0.0.1:8788"]


def test_token_validation_and_token_file(tmp_path):
    with pytest.raises(HttpConfigError, match="at least 32"):
        make_settings(tmp_path, TGSEARCH_HTTP_TOKEN="short")
    with pytest.raises(HttpConfigError, match="Cannot read"):
        make_settings(tmp_path, TGSEARCH_HTTP_TOKEN_FILE=str(tmp_path / "missing"))
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")
    token_file.chmod(0o644)
    with pytest.raises(HttpConfigError, match="chmod 600"):
        make_settings(tmp_path, TGSEARCH_HTTP_TOKEN_FILE=str(token_file))
    token_file.chmod(0o600)
    settings = make_settings(tmp_path, TGSEARCH_HTTP_TOKEN_FILE=str(token_file))
    assert settings.token == TOKEN


def test_allowed_hosts_defaults_and_overrides(tmp_path):
    settings = make_settings(tmp_path, host="127.0.0.1", port=8888)
    assert settings.allowed_hosts == ["127.0.0.1:8888"]

    settings = make_settings(tmp_path, host="172.16.0.5", port=8788, TGSEARCH_HTTP_TOKEN=TOKEN)
    assert "172.16.0.5:8788" in settings.allowed_hosts
    assert "localhost:8788" in settings.allowed_hosts

    settings = make_settings(
        tmp_path,
        allowed_host=["mcp.local:8788"],
        TGSEARCH_HTTP_ALLOWED_HOSTS="ignored:1",
        TGSEARCH_HTTP_TOKEN=TOKEN,
    )
    assert settings.allowed_hosts == ["mcp.local:8788"]

    settings = make_settings(
        tmp_path,
        TGSEARCH_HTTP_ALLOWED_HOSTS="a.example:1,b.example:2",
    )
    assert settings.allowed_hosts == ["a.example:1", "b.example:2"]


def test_env_limits_are_parsed_and_validated(tmp_path):
    settings = make_settings(
        tmp_path,
        TGSEARCH_HTTP_MAX_SESSIONS="8",
        TGSEARCH_HTTP_SESSION_IDLE_TIMEOUT="60",
        TGSEARCH_HTTP_MAX_BODY_BYTES="1024",
        TGSEARCH_HTTP_RATE_PER_MIN="5",
        TGSEARCH_HTTP_MAX_CONCURRENT="2",
    )
    assert settings.max_sessions == 8
    assert settings.session_idle_timeout == 60.0
    assert settings.max_body_bytes == 1024
    assert settings.rate_per_min == 5
    assert settings.max_concurrent == 2
    with pytest.raises(HttpConfigError, match="integer"):
        make_settings(tmp_path, TGSEARCH_HTTP_MAX_SESSIONS="nope")
    with pytest.raises(HttpConfigError, match=">= 1"):
        make_settings(tmp_path, TGSEARCH_HTTP_RATE_PER_MIN="0")


def test_validate_rejects_bad_port_and_path():
    settings = HttpSettings(port=0, allowed_hosts=["127.0.0.1:0"])
    with pytest.raises(HttpConfigError, match="port"):
        validate_http_settings(settings)
    settings = HttpSettings(path="mcp", allowed_hosts=["127.0.0.1:8788"])
    with pytest.raises(HttpConfigError, match="path"):
        validate_http_settings(settings)


# --------------------------------------------------------------------------- #
# Unit: middleware, health, auth, limits, audit logs
# --------------------------------------------------------------------------- #


def test_auth_middleware_and_healthz(tmp_path, monkeypatch):
    monkeypatch.setenv("TGSEARCH_HOME", str(tmp_path))
    settings = make_settings(tmp_path, allowed_host=["testserver"], TGSEARCH_HTTP_TOKEN=TOKEN)
    app = build_http_app(server.mcp, settings)
    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        payload = health.json()
        assert payload == {"status": "ok", "version": __version__, "logged_in": False}

        unauthorized = client.post("/mcp", json={})
        assert unauthorized.status_code == 401
        assert unauthorized.headers.get("www-authenticate") == "Bearer"
        assert TOKEN not in unauthorized.text

        wrong = client.post(
            "/mcp", json={}, headers={"Authorization": "Bearer " + "x" * 40}
        )
        assert wrong.status_code == 401

        # Valid token gets past auth (the MCP body is intentionally invalid).
        authorized = client.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {TOKEN}"}
        )
        assert authorized.status_code != 401


def test_allowed_host_rejects_foreign_host(tmp_path, monkeypatch):
    monkeypatch.setenv("TGSEARCH_HOME", str(tmp_path))
    settings = make_settings(
        tmp_path, allowed_host=["allowed.example:8788"], TGSEARCH_HTTP_TOKEN=TOKEN
    )
    app = build_http_app(server.mcp, settings)
    with TestClient(app) as client:
        response = client.post(
            "/mcp",
            json={},
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Host": "evil.example:8788",
                "Content-Type": "application/json",
            },
        )
        assert response.status_code == 421


def test_rate_limiter_token_bucket():
    now = [0.0]
    limiter = RateLimiter(2, clock=lambda: now[0])
    assert limiter.allow("client")[0] is True
    assert limiter.allow("client")[0] is True
    allowed, retry = limiter.allow("client")
    assert allowed is False
    assert retry > 0
    # Other clients have independent buckets.
    assert limiter.allow("other")[0] is True
    now[0] = 30.0  # half a minute -> one token refilled at 2/min
    assert limiter.allow("client")[0] is True


class FakeRequest:
    def __init__(self, token: str | None = None, host: str = "127.0.0.1"):
        self.headers = {"authorization": f"Bearer {token}"} if token else {}
        self.client = SimpleNamespace(host=host)


class FakeCtx:
    def __init__(self, method="tools/call", params=None, request=None, request_id=1):
        self.method = method
        self.params = params or {}
        self.request = request
        self.request_id = request_id
        self.connection = SimpleNamespace(session_id=None)


class FakeResult:
    def __init__(self, structured_content):
        self.structured_content = structured_content


def test_audit_tool_call_json_no_secrets(capsys):
    settings = HttpSettings(token=TOKEN, rate_per_min=10)
    middleware = ToolAuditMiddleware(
        rate_limiter=RateLimiter(10),
        semaphore=asyncio.Semaphore(4),
        settings=settings,
    )
    ctx = FakeCtx(
        params={"name": "tg_search_index", "arguments": {"query": "private query text"}},
        request=FakeRequest(TOKEN),
        request_id=7,
    )

    async def call_next(_ctx):
        return FakeResult({"ok": True})

    result = asyncio.run(middleware(ctx, call_next))
    assert result.structured_content == {"ok": True}
    lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert lines
    events = [json.loads(line) for line in lines]
    tool_call = next(e for e in events if e["event"] == "tool_call")
    assert tool_call["tool"] == "tg_search_index"
    assert tool_call["ok"] is True
    assert tool_call["request_id"] == 7
    assert tool_call["error_code"] is None
    assert "duration_ms" in tool_call
    assert TOKEN not in "\n".join(lines)
    assert "private query text" not in "\n".join(lines)
    assert "tok:" in tool_call["client"]


def test_rate_limit_returns_structured_mcp_error(capsys):
    settings = HttpSettings(token=TOKEN, rate_per_min=1)
    middleware = ToolAuditMiddleware(
        rate_limiter=RateLimiter(1),
        semaphore=asyncio.Semaphore(4),
        settings=settings,
    )
    ctx = FakeCtx(params={"name": "tg_status", "arguments": {}}, request=FakeRequest(TOKEN))

    async def call_next(_ctx):
        return FakeResult({"ok": True})

    asyncio.run(middleware(ctx, call_next))
    with pytest.raises(MCPError) as excinfo:
        asyncio.run(middleware(ctx, call_next))
    assert excinfo.value.code == 429
    assert excinfo.value.data["error"] == "rate_limited"
    records = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert any(r.get("error_code") == "rate_limited" for r in records)


def test_heavy_tool_semaphore_serializes_calls():
    async def scenario():
        settings = HttpSettings(token=TOKEN, max_concurrent=1)
        semaphore = asyncio.Semaphore(1)
        middleware = ToolAuditMiddleware(
            rate_limiter=RateLimiter(100),
            semaphore=semaphore,
            settings=settings,
        )
        active = 0
        max_active = 0
        release = asyncio.Event()

        async def call_next(_ctx):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await release.wait()
            active -= 1
            return FakeResult({"ok": True})

        ctx = FakeCtx(
            params={"name": "tg_index_chat", "arguments": {"chat": "@x"}},
            request=FakeRequest(TOKEN),
        )
        first = asyncio.create_task(middleware(ctx, call_next))
        await asyncio.sleep(0.02)
        second = asyncio.create_task(middleware(ctx, call_next))
        await asyncio.sleep(0.02)
        # The first is inside the semaphore; the second is waiting behind it.
        assert max_active == 1
        release.set()
        await asyncio.gather(first, second)
        assert max_active == 1

    asyncio.run(scenario())


def test_emit_event_is_json_line(capsys):
    emit_event("tool_call", tool="tg_status", ok=True)
    line = capsys.readouterr().err.strip()
    record = json.loads(line)
    assert record["event"] == "tool_call"
    assert record["level"] == "INFO"
    assert record["ts"].endswith("Z")


def test_bearer_middleware_direct_constant_time_rejection():
    called = []

    async def inner(scope, receive, send):
        called.append(True)

    async def send(_message):
        pass

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    middleware = BearerAuthMiddleware(inner, token=TOKEN)
    messages = []

    async def capture(message):
        messages.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(b"authorization", b"Bearer wrong")],
    }
    asyncio.run(middleware(scope, receive, capture))
    assert not called
    assert messages and messages[0]["status"] == 401


# --------------------------------------------------------------------------- #
# Integration: real server subprocess + MCP client
# --------------------------------------------------------------------------- #


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def clean_env(home: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("TG_", "TGSEARCH_"))
    }
    env["TGSEARCH_HOME"] = home
    pythonpath = [str(ROOT / "src"), env.get("PYTHONPATH", "")]
    env["PYTHONPATH"] = os.pathsep.join(part for part in pythonpath if part)
    if extra:
        env.update(extra)
    return env


def http_request(url: str, *, method: str = "GET", headers=None, data: bytes | None = None):
    request = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


def wait_health(base_url: str, proc: subprocess.Popen | None = None, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            raise AssertionError(f"server exited early ({proc.returncode}): {err}")
        try:
            status, body, _ = http_request(f"{base_url}/healthz")
            if status == 200:
                return json.loads(body)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(0.05)
    raise AssertionError(f"healthz did not become ready: {last_error}")


@contextlib.contextmanager
def running_http_server(home: str, extra_args=None, extra_env=None):
    port = free_port()
    args = [sys.executable, "-m", "tgsearch_mcp", "serve", "--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(port), "--json-response"]
    args.extend(extra_args or [])
    env = clean_env(home, extra_env)
    proc = subprocess.Popen(
        args,
        env=env,
        cwd=home,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        health = wait_health(base_url, proc)
        yield proc, base_url, health
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


async def _mcp_client_check(url: str, headers: dict[str, str], stateless: bool = False):
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(headers=headers, trust_env=False, timeout=10.0) as http_client:
        async with streamable_http_client(url, http_client=http_client) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                assert init.server_info.name == "tgsearch"
                tools = await session.list_tools()
                names = {tool.name for tool in tools.tools}
                assert len(names) == 13
                assert "tg_status" in names
                result = await session.call_tool("tg_status", {})
                payload = result.structured_content or {}
                assert payload.get("ok") is True
                assert payload.get("configured") is False
                return sorted(names)


def test_integration_http_mcp_client_auth_and_health(tmp_path):
    token = "a" * 48
    with running_http_server(
        str(tmp_path),
        extra_env={"TGSEARCH_HTTP_TOKEN": token},
    ) as (proc, base_url, health):
        assert health == {"status": "ok", "version": __version__, "logged_in": False}
        # /healthz is public; /mcp without or with wrong token is 401.
        status, body, _ = http_request(f"{base_url}/healthz")
        assert status == 200 and json.loads(body)["status"] == "ok"
        for headers in ({}, {"Authorization": "Bearer " + "b" * 48}):
            status, _, resp_headers = http_request(
                f"{base_url}/mcp",
                method="POST",
                headers={"Content-Type": "application/json", **headers},
                data=b"{}",
            )
            assert status == 401
            normalized = {k.lower(): v for k, v in resp_headers.items()}
            assert normalized.get("www-authenticate") == "Bearer"

        names = asyncio.run(
            _mcp_client_check(f"{base_url}/mcp", {"Authorization": f"Bearer {token}"})
        )
        assert set(names) == {
            "tg_status",
            "tg_find_chats",
            "tg_get_chat",
            "tg_get_chat_members",
            "tg_list_contacts",
            "tg_list_topics",
            "tg_search_messages",
            "tg_search_global",
            "tg_get_messages",
            "tg_index_chat",
            "tg_index_dialogs",
            "tg_index_status",
            "tg_search_index",
        }
        proc.terminate()
        out, err = proc.communicate(timeout=5)
        assert out == b""
        text = err.decode("utf-8", "replace")
        assert token not in text
        assert "Traceback" not in text
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
        events = [r["event"] for r in records]
        assert "server_start" in events
        assert "tool_call" in events
        assert "server_stop" in events
        tool_call = next(r for r in records if r.get("event") == "tool_call")
        assert {"tool", "duration_ms", "ok", "error_code", "client", "request_id"} <= set(tool_call)


def test_integration_two_clients_and_stateless(tmp_path):
    token = "c" * 48

    async def two_clients(url: str, headers: dict[str, str]):
        await asyncio.gather(
            _mcp_client_check(url, headers),
            _mcp_client_check(url, headers),
        )

    with running_http_server(
        str(tmp_path), extra_env={"TGSEARCH_HTTP_TOKEN": token}
    ) as (_proc, base_url, _health):
        asyncio.run(two_clients(f"{base_url}/mcp", {"Authorization": f"Bearer {token}"}))

    (tmp_path / "stateless").mkdir()
    with running_http_server(
        str(tmp_path / "stateless"),
        extra_args=["--stateless-http"],
        extra_env={"TGSEARCH_HTTP_TOKEN": token},
    ) as (_proc, base_url, _health):
        asyncio.run(
            _mcp_client_check(
                f"{base_url}/mcp", {"Authorization": f"Bearer {token}"}, stateless=True
            )
        )


def test_integration_sigterm_graceful(tmp_path):
    token = "d" * 48
    with running_http_server(
        str(tmp_path), extra_env={"TGSEARCH_HTTP_TOKEN": token}
    ) as (proc, _base_url, _health):
        started = time.monotonic()
        proc.terminate()
        out, err = proc.communicate(timeout=5)
        elapsed = time.monotonic() - started
        assert elapsed < 5
        assert "Traceback" not in err.decode("utf-8", "replace")
        assert proc.returncode in (0, -15)
        assert out == b""


def test_integration_stdio_regression(tmp_path):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def run():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "tgsearch_mcp", "serve"],
            env=clean_env(str(tmp_path)),
            cwd=str(tmp_path),
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = sorted(tool.name for tool in tools.tools)
                assert len(names) == 13
                result = await session.call_tool("tg_status", {})
                assert (result.structured_content or {}).get("ok") is True

    asyncio.run(run())


def test_cli_non_loopback_refuses_cleanly(tmp_path):
    env = clean_env(str(tmp_path))
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "tgsearch_mcp",
            "serve",
            "--transport",
            "streamable-http",
            "--host",
            "0.0.0.0",
            "--port",
            str(free_port()),
        ],
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 2
    assert "non-loopback" in proc.stderr
    assert proc.stdout == ""
