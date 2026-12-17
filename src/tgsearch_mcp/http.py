"""HTTP transports, authentication, limits and audit logging for tgsearch-mcp.

The stdio transport stays untouched: this module is only imported when
`tgsearch-mcp serve` is run with an HTTP transport.  The server is meant to be
reached through a loopback-only listener or an authenticated endpoint; it
never exposes Telegram credentials or session strings.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import stat
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .config import load_config

TOKEN_MIN_LENGTH = 32
DEFAULT_MAX_SESSIONS = 32
DEFAULT_SESSION_IDLE_TIMEOUT = 1800.0
DEFAULT_MAX_BODY_BYTES = 4 * 1024 * 1024
DEFAULT_RATE_PER_MIN = 60
DEFAULT_MAX_CONCURRENT = 4
HEAVY_TOOLS = frozenset({"tg_index_chat", "tg_index_dialogs"})


class HttpConfigError(Exception):
    """Invalid HTTP/server configuration (CLI must exit non-zero)."""


@dataclass
class HttpSettings:
    transport: str = "streamable-http"
    host: str = "127.0.0.1"
    port: int = 8788
    path: str = "/mcp"
    stateless_http: bool = False
    json_response: bool = True
    allowed_hosts: list[str] = field(default_factory=list)
    token: str | None = field(default=None, repr=False)
    max_sessions: int = DEFAULT_MAX_SESSIONS
    session_idle_timeout: float = DEFAULT_SESSION_IDLE_TIMEOUT
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    rate_per_min: int = DEFAULT_RATE_PER_MIN
    max_concurrent: int = DEFAULT_MAX_CONCURRENT

    @property
    def auth_mode(self) -> str:
        return "bearer" if self.token else "none"


def _env_value(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _env_int(env: Mapping[str, str], name: str, default: int, minimum: int = 1) -> int:
    raw = _env_value(env, name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise HttpConfigError(f"{name} must be an integer.") from exc
    if value < minimum:
        raise HttpConfigError(f"{name} must be >= {minimum}.")
    return value


def _env_float(env: Mapping[str, str], name: str, default: float, minimum: float = 0.0) -> float:
    raw = _env_value(env, name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise HttpConfigError(f"{name} must be a number.") from exc
    if value <= minimum:
        raise HttpConfigError(f"{name} must be > {minimum}.")
    return value


def is_loopback_host(host: str) -> bool:
    value = (host or "").strip().strip("[]")
    if not value:
        return False
    if value.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _host_port(host: str, port: int) -> str:
    value = host.strip()
    if ":" in value and not value.startswith("["):
        value = f"[{value}]"
    return f"{value}:{port}"


def _resolve_token(env: Mapping[str, str]) -> str | None:
    token = _env_value(env, "TGSEARCH_HTTP_TOKEN")
    token_file = _env_value(env, "TGSEARCH_HTTP_TOKEN_FILE")
    if token is None and token_file:
        path = Path(token_file).expanduser()
        try:
            st = path.stat()
        except OSError as exc:
            raise HttpConfigError(
                f"Cannot read TGSEARCH_HTTP_TOKEN_FILE: {path} ({exc.strerror or exc})."
            ) from exc
        if not stat.S_ISREG(st.st_mode):
            raise HttpConfigError("TGSEARCH_HTTP_TOKEN_FILE must point to a regular file.")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise HttpConfigError(
                "TGSEARCH_HTTP_TOKEN_FILE must not be readable by group/others (use chmod 600)."
            )
        try:
            token = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise HttpConfigError(
                f"Cannot read TGSEARCH_HTTP_TOKEN_FILE: {path} ({exc.strerror or exc})."
            ) from exc
        if not token:
            raise HttpConfigError("TGSEARCH_HTTP_TOKEN_FILE is empty.")
    if token is not None and len(token) < TOKEN_MIN_LENGTH:
        raise HttpConfigError(
            f"HTTP bearer token must be at least {TOKEN_MIN_LENGTH} characters."
        )
    return token


def _resolve_allowed_hosts(
    args: Any,
    env: Mapping[str, str],
    host: str,
    port: int,
) -> list[str]:
    cli_hosts = getattr(args, "allowed_host", None)
    if cli_hosts:
        hosts = list(cli_hosts)
    else:
        raw = _env_value(env, "TGSEARCH_HTTP_ALLOWED_HOSTS")
        if raw:
            hosts = [part.strip() for part in raw.replace(",", " ").split() if part.strip()]
        else:
            hosts = [_host_port(host, port)]
    if not is_loopback_host(host):
        for extra in (_host_port(host, port), _host_port("localhost", port)):
            if extra not in hosts:
                hosts.append(extra)
    # De-duplicate while preserving order.
    seen: set[str] = set()
    out: list[str] = []
    for item in hosts:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def load_http_settings(args: Any, env: Mapping[str, str] | None = None) -> HttpSettings:
    """Build and validate HTTP settings from CLI args and environment."""
    env = os.environ if env is None else env
    transport = getattr(args, "transport", "streamable-http") or "streamable-http"
    host = getattr(args, "host", "127.0.0.1") or "127.0.0.1"
    port = int(getattr(args, "port", 8788))
    path = getattr(args, "path", "/mcp") or "/mcp"
    if not path.startswith("/"):
        path = "/" + path

    token = _resolve_token(env)

    settings = HttpSettings(
        transport=transport,
        host=host,
        port=port,
        path=path,
        stateless_http=bool(getattr(args, "stateless_http", False)),
        json_response=bool(getattr(args, "json_response", True)),
        allowed_hosts=_resolve_allowed_hosts(args, env, host, port),
        token=token,
        max_sessions=_env_int(env, "TGSEARCH_HTTP_MAX_SESSIONS", DEFAULT_MAX_SESSIONS),
        session_idle_timeout=_env_float(
            env, "TGSEARCH_HTTP_SESSION_IDLE_TIMEOUT", DEFAULT_SESSION_IDLE_TIMEOUT
        ),
        max_body_bytes=_env_int(env, "TGSEARCH_HTTP_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES),
        rate_per_min=_env_int(env, "TGSEARCH_HTTP_RATE_PER_MIN", DEFAULT_RATE_PER_MIN),
        max_concurrent=_env_int(env, "TGSEARCH_HTTP_MAX_CONCURRENT", DEFAULT_MAX_CONCURRENT),
    )
    validate_http_settings(settings)
    return settings


def validate_http_settings(settings: HttpSettings) -> None:
    if settings.transport == "stdio":
        return
    if settings.transport not in {"streamable-http"}:
        raise HttpConfigError(
            "Unsupported HTTP transport; use streamable-http (stdio is the default)."
        )
    if not settings.host:
        raise HttpConfigError("--host must not be empty.")
    if not (1 <= settings.port <= 65535):
        raise HttpConfigError("--port must be between 1 and 65535.")
    if not settings.path.startswith("/"):
        raise HttpConfigError("--path must start with '/'.")
    if settings.token is not None and len(settings.token) < TOKEN_MIN_LENGTH:
        raise HttpConfigError(
            f"HTTP bearer token must be at least {TOKEN_MIN_LENGTH} characters."
        )
    if not is_loopback_host(settings.host) and settings.auth_mode == "none":
        raise HttpConfigError(
            "Refusing to start on a non-loopback address without authentication. "
            "Set TGSEARCH_HTTP_TOKEN or TGSEARCH_HTTP_TOKEN_FILE."
        )


# --------------------------------------------------------------------------- #
# Audit logging
# --------------------------------------------------------------------------- #

_log_lock = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def emit_event(event: str, *, level: str = "INFO", **fields: Any) -> None:
    """Write one JSON object per line to stderr. Never pass secrets here."""
    record: dict[str, Any] = {"ts": _utc_now(), "level": level, "event": event}
    record.update(fields)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with _log_lock:
        print(line, file=sys.stderr, flush=True)


class JsonLogFormatter(logging.Formatter):
    """JSON formatter for uvicorn/stdlib log records (stderr, no secrets)."""

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {
                "ts": _utc_now(),
                "level": record.levelname,
                "event": "log",
                "logger": record.name,
                "message": record.getMessage(),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )


JSON_LOG_CONFIG: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "json": {"()": "tgsearch_mcp.http.JsonLogFormatter"},
    },
    "handlers": {
        "stderr": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "stream": "ext://sys.stderr",
        },
    },
    "loggers": {
        "uvicorn": {"handlers": ["stderr"], "level": "WARNING", "propagate": False},
        "uvicorn.error": {"handlers": ["stderr"], "level": "WARNING", "propagate": False},
        "uvicorn.access": {"handlers": ["stderr"], "level": "WARNING", "propagate": False},
    },
}


# --------------------------------------------------------------------------- #
# Authentication middleware
# --------------------------------------------------------------------------- #


class BearerAuthMiddleware:
    """ASGI wrapper checking `Authorization: Bearer <token>` on every route.

    `/healthz` is deliberately public.  Comparison is constant-time and the
    token is never logged or included in responses.
    """

    def __init__(
        self,
        app: ASGIApp,
        token: str | None,
        public_paths: tuple[str, ...] = ("/healthz",),
        mcp_path: str = "/mcp",
    ) -> None:
        self.app = app
        self.token = token
        self.public_paths = set(public_paths)
        self.mcp_path = mcp_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path in self.public_paths:
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        if self.token:
            authorization = headers.get("authorization", "")
            scheme, _, credentials = authorization.partition(" ")
            authorized = scheme.lower() == "bearer" and hmac.compare_digest(
                credentials.strip().encode("utf-8"), self.token.encode("utf-8")
            )
            if not authorized:
                response = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return

        method = scope.get("method", "")
        if method == "DELETE" and path == self.mcp_path:
            status: int | None = None

            async def send_wrapper(message: Message) -> None:
                nonlocal status
                if message.get("type") == "http.response.start":
                    status = int(message.get("status", 0))
                await send(message)

            await self.app(scope, receive, send_wrapper)
            emit_event(
                "session_end",
                transport="http",
                client=_client_key(headers.get("authorization", ""), _scope_host(scope)),
                session_id=headers.get("mcp-session-id"),
                status=status,
            )
            return
        await self.app(scope, receive, send)


# --------------------------------------------------------------------------- #
# Rate limiting, concurrency and tool-call audit
# --------------------------------------------------------------------------- #


class RateLimiter:
    """Simple token bucket per client (key = token fingerprint or remote IP)."""

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic) -> None:
        if per_minute <= 0:
            raise ValueError("per_minute must be positive")
        self.capacity = float(per_minute)
        self.refill_per_second = per_minute / 60.0
        self.clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> tuple[bool, float]:
        now = self.clock() if now is None else now
        with self._lock:
            tokens, last = self._buckets.get(key, (self.capacity, now))
            elapsed = max(0.0, now - last)
            tokens = min(self.capacity, tokens + elapsed * self.refill_per_second)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                return True, 0.0
            self._buckets[key] = (tokens, now)
            retry = (1.0 - tokens) / self.refill_per_second
            return False, retry


def _client_key(auth_header: str, remote_host: str | None) -> str:
    scheme, _, credentials = (auth_header or "").partition(" ")
    if scheme.lower() == "bearer" and credentials.strip():
        digest = hashlib.sha256(credentials.strip().encode("utf-8")).hexdigest()[:12]
        return f"tok:{digest}"
    return f"ip:{remote_host or 'unknown'}"


def _scope_host(scope: Mapping[str, Any] | None) -> str | None:
    if scope is None:
        return None
    client = scope.get("client")
    return str(client[0]) if client else None


def client_key(request: Any) -> str:
    """Stable, non-secret client identifier for logs and rate limiting."""
    if request is None:
        return "ip:unknown"
    headers = getattr(request, "headers", None)
    auth = headers.get("authorization", "") if headers is not None else ""
    remote = getattr(request, "client", None)
    host = getattr(remote, "host", None) if remote is not None else None
    if not host:
        host = _scope_host(getattr(request, "scope", None))
    return _client_key(auth, host)


def _result_error_code(result: Any) -> str | None:
    payload = getattr(result, "structured_content", None)
    if payload is None:
        payload = getattr(result, "structuredContent", None)
    if isinstance(payload, dict) and payload.get("ok") is False:
        return str(payload.get("error") or "tool_error")
    if getattr(result, "is_error", False) or getattr(result, "isError", False):
        return "tool_error"
    return None


class ToolAuditMiddleware:
    """MCP server middleware: rate limit, heavy-call semaphore, audit logs."""

    def __init__(
        self,
        *,
        rate_limiter: RateLimiter,
        semaphore: Any,
        settings: HttpSettings,
    ) -> None:
        self.rate_limiter = rate_limiter
        self.semaphore = semaphore
        self.settings = settings

    async def __call__(self, ctx: Any, call_next: Callable[[Any], Any]) -> Any:
        method = getattr(ctx, "method", "")
        request = getattr(ctx, "request", None)
        client = client_key(request)
        request_id = getattr(ctx, "request_id", None)

        if method == "initialize":
            result = await call_next(ctx)
            session_id = None
            try:
                session_id = ctx.connection.session_id
            except Exception:
                pass
            emit_event(
                "session_start",
                transport=self.settings.transport,
                client=client,
                session_id=session_id,
                request_id=request_id,
            )
            return result

        if method != "tools/call":
            return await call_next(ctx)

        params = getattr(ctx, "params", None) or {}
        tool = str(params.get("name") or "unknown") if isinstance(params, Mapping) else "unknown"
        start = time.monotonic()
        allowed, retry = self.rate_limiter.allow(client)
        if not allowed:
            emit_event(
                "tool_call",
                tool=tool,
                duration_ms=0.0,
                ok=False,
                error_code="rate_limited",
                client=client,
                request_id=request_id,
            )
            raise MCPError(
                code=429,
                message="rate_limited",
                data={"ok": False, "error": "rate_limited", "retry_after": max(1, int(retry) + 1)},
            )

        ok = True
        error_code: str | None = None
        try:
            if tool in HEAVY_TOOLS:
                async with self.semaphore:
                    result = await call_next(ctx)
            else:
                result = await call_next(ctx)
            error_code = _result_error_code(result)
            if error_code:
                ok = False
            return result
        except MCPError as exc:
            ok = False
            if exc.code == 429:
                error_code = "rate_limited"
            else:
                error_code = f"mcp_error_{exc.code}"
            raise
        except Exception as exc:  # noqa: BLE001 - observe and re-raise
            ok = False
            error_code = type(exc).__name__
            raise
        finally:
            duration_ms = round((time.monotonic() - start) * 1000.0, 2)
            emit_event(
                "tool_call",
                tool=tool,
                duration_ms=duration_ms,
                ok=ok,
                error_code=error_code,
                client=client,
                request_id=request_id,
            )


# --------------------------------------------------------------------------- #
# Application assembly
# --------------------------------------------------------------------------- #


def _health_payload() -> dict[str, Any]:
    logged_in = False
    try:
        cfg = load_config()
        logged_in = bool(cfg.api_configured and cfg.session_configured)
    except Exception:
        logged_in = False
    return {"status": "ok", "version": __version__, "logged_in": logged_in}


async def _healthz(_request: Request) -> Response:
    return JSONResponse(_health_payload())


def transport_security(settings: HttpSettings) -> TransportSecuritySettings:
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(settings.allowed_hosts),
        allowed_origins=[],
    )


def install_tool_middleware(
    mcp_server: Any,
    settings: HttpSettings,
    *,
    rate_limiter: RateLimiter | None = None,
    semaphore: Any = None,
) -> tuple[RateLimiter, Any]:
    """Attach the audit/limit middleware to the shared MCPServer instance."""
    import asyncio

    limiter = rate_limiter or RateLimiter(settings.rate_per_min)
    sem = semaphore if semaphore is not None else asyncio.Semaphore(settings.max_concurrent)
    mcp_server.middleware[:] = [
        item for item in mcp_server.middleware if not isinstance(item, ToolAuditMiddleware)
    ]
    mcp_server.middleware.append(
        ToolAuditMiddleware(rate_limiter=limiter, semaphore=sem, settings=settings)
    )
    return limiter, sem


def build_http_app(mcp_server: Any, settings: HttpSettings) -> ASGIApp:
    """Build the Starlette MCP app, add /healthz, and wrap with bearer auth."""
    validate_http_settings(settings)
    sec = transport_security(settings)
    app = mcp_server.streamable_http_app(
        streamable_http_path=settings.path,
        json_response=settings.json_response,
        stateless_http=settings.stateless_http,
        max_request_body_size=settings.max_body_bytes,
        session_idle_timeout=settings.session_idle_timeout,
        max_sessions=settings.max_sessions,
        transport_security=sec,
        host=settings.host,
    )
    # The health route is deliberately outside bearerauth and only exposes
    # status/version/login-boolean, never paths or secrets.
    app.router.routes.insert(0, Route("/healthz", endpoint=_healthz, methods=["GET"]))

    install_tool_middleware(mcp_server, settings)

    return BearerAuthMiddleware(
        app,
        token=settings.token,
        public_paths=("/healthz",),
        mcp_path=settings.path,
    )


def run_http_server(settings: HttpSettings) -> int:
    """Run uvicorn with the configured HTTP transport and graceful shutdown."""
    validate_http_settings(settings)
    import contextlib
    import signal
    import threading

    import uvicorn
    from uvicorn.server import HANDLED_SIGNALS

    class GracefulServer(uvicorn.Server):
        """Uvicorn server that does not re-raise the signal after shutdown.

        Uvicorn's default handler re-raises SIGTERM/SIGINT after graceful
        shutdown, killing the process before our audit `server_stop` event can
        be emitted. We keep the graceful shutdown but return normally instead.
        """

        @contextlib.contextmanager
        def capture_signals(self):
            if threading.current_thread() is not threading.main_thread():
                yield
                return
            original = {sig: signal.signal(sig, self.handle_exit) for sig in HANDLED_SIGNALS}
            try:
                yield
            finally:
                for sig, handler in original.items():
                    signal.signal(sig, handler)

    from .server import mcp

    app = build_http_app(mcp, settings)
    emit_event(
        "server_start",
        host=settings.host,
        port=settings.port,
        transport=settings.transport,
        auth_mode=settings.auth_mode,
    )
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_config=JSON_LOG_CONFIG,
        access_log=False,
        timeout_graceful_shutdown=5,
    )
    server = GracefulServer(config)
    try:
        server.run()
    finally:
        try:
            mcp.middleware[:] = [
                item for item in mcp.middleware if not isinstance(item, ToolAuditMiddleware)
            ]
        except Exception:
            pass
        emit_event(
            "server_stop",
            host=settings.host,
            port=settings.port,
            transport=settings.transport,
            auth_mode=settings.auth_mode,
        )
    return 0
