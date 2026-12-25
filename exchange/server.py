"""HTTP-вход: MCP на /mcp и простые вызовы на /v1/<инструмент>. Только стандартная библиотека."""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import socket
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .core import Exchange, Refused
from .tools import INSTRUCTIONS, SCHEMAS, TOOLS, call

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")
META = "io.modelcontextprotocol/"
MAX_BODY = 128 * 1024
SERVER_INFO = {"name": "agent-mailbox", "title": "Обмен агентов", "version": __version__}


class RpcError(Exception):
    def __init__(self, code: int, message: str, status: int = 200, data: dict | None = None):
        super().__init__(message)
        self.status = status
        self.body = {"code": code, "message": message, **({"data": data} if data else {})}


def decode_header(value: str) -> str:
    """Не-ASCII значения клиент передаёт как =?base64?...?= (спецификация 2026-07-28)."""
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode()
        except (binascii.Error, UnicodeDecodeError):
            return ""
    return value


def rpc(exchange: Exchange, me: str, message: dict, headers) -> dict:
    """Ответ на один запрос JSON-RPC. Понимает и новую версию без рукопожатия, и прежние с initialize."""
    method, params = message.get("method"), message.get("params") or {}
    if not isinstance(params, dict):
        raise RpcError(-32602, "params must be an object", 400)
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    asked = meta.get(META + "protocolVersion")
    in_header = headers.get("MCP-Protocol-Version")
    modern = asked is not None or in_header not in (None, *LEGACY)
    if modern:
        if asked != in_header:
            raise RpcError(-32020, "Header mismatch: MCP-Protocol-Version", 400)
        if asked != MODERN:
            raise RpcError(-32022, "Unsupported protocol version", 400,
                           {"supported": [MODERN, *LEGACY], "requested": asked})
        if headers.get("Mcp-Method") != method:
            raise RpcError(-32020, "Header mismatch: Mcp-Method", 400)
        if method == "tools/call" and decode_header(headers.get("Mcp-Name") or "") != params.get("name"):
            raise RpcError(-32020, "Header mismatch: Mcp-Name", 400)

    extra = {"resultType": "complete"} if modern else {}
    cache = {"ttlMs": 300_000, "cacheScope": "private"} if modern else {}
    if method == "initialize" and not modern:
        wanted = params.get("protocolVersion")
        return {"protocolVersion": wanted if wanted in LEGACY else LEGACY[0], "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}
    if method == "server/discover" and modern:
        return {**extra, **cache, "supportedVersions": [MODERN, *LEGACY], "capabilities": {"tools": {}},
                "_meta": {META + "serverInfo": SERVER_INFO}, "instructions": INSTRUCTIONS}
    if method == "ping" and not modern:
        return {}
    if method == "tools/list":
        return {**extra, **cache, "tools": TOOLS}
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in SCHEMAS:
            raise RpcError(-32602, f"Unknown tool: {name}")
        try:
            result, failed = call(exchange, me, name, params.get("arguments") or {}), False
        except Refused as refusal:
            result, failed = {"error": refusal.code, "message": refusal.text}, True
        text = json.dumps(result, ensure_ascii=False, indent=1)
        return {**extra, "content": [{"type": "text", "text": text}], "isError": failed}
    raise RpcError(-32601, "Method not found", 404 if modern else 200)


def internal(error: Exception) -> dict:
    return {"code": -32603, "message": f"сбой обмена: {type(error).__name__}. Не повторяй вызов без изменений"}


class Handler(BaseHTTPRequestHandler):
    # Соединение на один запрос. Иначе непрочитанный хвост одного запроса станет началом следующего, а за прокси
    # следующий - это уже другой участник.
    protocol_version = "HTTP/1.0"
    server_version = "agent-mailbox"
    sys_version = ""
    timeout = 20
    server: "Server"

    def do_GET(self):
        if not self._allowed():
            return
        if self.path.partition("?")[0] == "/health":
            self._json(200, {"ok": True, "paused": self.server.exchange.paused()})
        else:
            self._json(405 if self.path.startswith("/mcp") else 404, {"error": "not_here"}, {"Allow": "POST"})

    def do_DELETE(self):
        if self._allowed():
            self._json(405, {"error": "no_sessions"}, {"Allow": "POST"})

    def do_POST(self):
        if not self._allowed():
            return
        try:
            self._serve()
        except sqlite3.OperationalError:
            self._json(503, {"error": "busy", "message": "база занята, повтори тот же вызов"})
        except (ConnectionError, TimeoutError):
            raise
        except Exception as error:  # noqa: BLE001
            self._json(500, {"error": "internal", "message": internal(error)["message"]})

    def _serve(self) -> None:
        me = self._who()  # до чтения тела: без ключа сервер ничего не принимает и не разбирает
        if me is None:
            return
        body = self._body()
        if body is None:
            return
        path = self.path.partition("?")[0]
        if path == "/mcp":
            self._mcp(me, body)
        elif path.startswith("/v1/") and path[4:] in SCHEMAS:
            self._plain(me, path[4:], body)
        else:
            self._json(404, {"error": "not_found"})

    # ---------- проверки на входе ----------

    def _allowed(self) -> bool:
        """Host и Origin сверяются, чтобы чужая страница в браузере не дошла до локального порта."""
        host = (self.headers.get("Host") or "").lower()
        origin = self.headers.get("Origin")
        site = origin.lower().partition("://")[2] if origin is not None else host
        if host in self.server.hosts and site in self.server.hosts | self.server.origins:
            return True
        self.server.exchange.note_rare("origin_refused", f"host {host[:80]}, origin {site[:80]}")
        self._json(403, {"error": "forbidden_origin"})
        return False

    def _body(self) -> object | None:
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if not 0 <= size <= MAX_BODY or self.headers.get("Transfer-Encoding"):
            self._json(413 if size > MAX_BODY else 411, {"error": "bad_length", "message": f"предел {MAX_BODY} байт"})
            return None
        raw = self.rfile.read(size)
        if len(raw) < size:  # связь оборвалась посреди запроса: ничего не выполняем
            return None
        try:
            body = json.loads(raw or b"{}")
            return [] if body is None else body
        except (ValueError, RecursionError):
            self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return None

    def _who(self) -> str | None:
        scheme, _, key = (self.headers.get("Authorization") or "").partition(" ")
        me = self.server.exchange.authenticate(key.strip()) if scheme.lower() == "bearer" and key else None
        if me is None:
            self.server.exchange.note_rare("auth_fail", self.client_address[0])
            self._json(401, {"error": "unauthorized", "message": "ключ не принят"},
                       {"WWW-Authenticate": 'Bearer realm="agent-mailbox"'})
        return me

    # ---------- ответы ----------

    def _mcp(self, me: str, message: object) -> None:
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            return
        if "id" not in message:
            self._json(202, None)
            return
        answer = {"jsonrpc": "2.0", "id": message["id"]}
        try:
            self._json(200, {**answer, "result": rpc(self.server.exchange, me, message, self.headers)})
        except RpcError as error:
            self._json(error.status, {**answer, "error": error.body})
        except sqlite3.OperationalError:
            raise
        except Exception as error:  # noqa: BLE001 - ошибка одного вызова видна агенту, а не рвёт связь
            self._json(500, {**answer, "error": internal(error)})

    def _plain(self, me: str, name: str, args: object) -> None:
        try:
            self._json(200, call(self.server.exchange, me, name, args))
        except Refused as refusal:
            self._json(422, {"error": refusal.code, "message": refusal.text})

    def _json(self, status: int, data: object, headers: dict | None = None) -> None:
        raw = b"" if data is None else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        if raw:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format, *args):
        pass  # кто и что делал, пишет журнал обмена; адреса и заголовки в логи не попадают


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, exchange: Exchange, host: str = "127.0.0.1", port: int = 0, public_hosts: tuple[str, ...] = (),
                 origins: tuple[str, ...] = ()):
        self.exchange = exchange
        super().__init__((host, port), Handler)
        local = {f"{name}:{self.server_port}" for name in ("127.0.0.1", "localhost")}
        self.origins = {origin.lower() for origin in origins}
        self.hosts = local | {host.lower() for host in public_hosts}

    def shutdown_request(self, request):
        """Недолго дочитать остаток: если закрыть сразу, отказ до чтения тела клиент увидит как обрыв."""
        with contextlib.suppress(OSError):
            request.shutdown(socket.SHUT_WR)
            request.settimeout(1)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and request.recv(65536):
                pass
        self.close_request(request)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)
